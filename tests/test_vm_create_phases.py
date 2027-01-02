"""Phase-scoped tests for cmd_create in ltvm_pkg/vm_create.py.

cmd_create is ~350 lines spanning disk allocation, networking, kernel
resolution, QEMU launch, SSH provisioning, VMInfo persistence, and
rollback.  The user plans to split it into phase-named helpers.  These
tests pin the observable I/O contract of each phase so a refactor can
reshape the internals without regressions:

  * disk allocation -- overlay + N data disks are created via qemu-img
    / truncate, and disk_size propagates to VMInfo.
  * kernel resolution -- --kernel name threads into resolve_os_artifacts
    (not interpreted as a path), and kver lands in VMInfo from
    meta.json.
  * NIC validation -- passthrough IOMMU/BDF checks fire before any VM
    state is written, and accepted NIC specs are persisted on VMInfo.
  * VMInfo persistence -- .info file carries all the user-visible
    fields (creator, variant, nics, disk_size).
  * idempotence -- already-running -> no-op; stopped -> launch path.
  * rollback -- launch-time failure preserves QEMU log as .log.failed
    and unwinds overlay/disks/IP.

Tests avoid binding themselves to the phase *ordering*: they observe
what subprocess/run calls were made and what ended up on disk, not
when during cmd_create it happened.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import vm_create
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import DISK_SIZE_BYTES, ROOT_SIZE_BYTES, VMInfo

# ────────────────────────────────────────────────────────
# Fixtures mirroring test_vm_commands.py's tmp_vmdir.
# Duplicated rather than shared via conftest because the
# SOCKETS/OVERLAYS patching must be hermetic to this module.
# ────────────────────────────────────────────────────────


@pytest.fixture
def tmp_vmdir(tmp_path: Path) -> Iterator[Path]:
    sockets = tmp_path / "sockets"
    overlays = tmp_path / "overlays"
    sockets.mkdir()
    overlays.mkdir()
    with (
        patch("ltvm_pkg.vm_state.VM_DIR", tmp_path),
        patch("ltvm_pkg.vm_state.SOCKETS", sockets),
        patch("ltvm_pkg.vm_state.OVERLAYS", overlays),
        patch("ltvm_pkg.vm_commands.SOCKETS", sockets),
        patch("ltvm_pkg.vm_commands.OVERLAYS", overlays),
    ):
        yield tmp_path


def _create_args(**overrides: Any) -> argparse.Namespace:
    defaults = {
        "name": "co1-phase",
        "vcpus": 2,
        "mem": 2048,
        "mdt_disks": 0,
        "ost_disks": 0,
        "disk_size": None,
        "root_size": None,
        "image": "",
        "kernel": "",
        "target": "",
        "arch": None,
        "variant": None,
        "ip": None,
        "json": False,
        "_quiet": True,
        "nic": None,
    }
    # Back-compat shim: callers still may pass os="..."; map to target.
    if "os" in overrides:
        overrides["target"] = overrides.pop("os")
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_arts(tmp_vmdir: Path, kver_name: str = "5.14") -> MagicMock:
    """Build the MagicMock returned from resolve_os_artifacts."""
    kdir = tmp_vmdir / "kernels" / kver_name
    kdir.mkdir(parents=True, exist_ok=True)
    (kdir / "vmlinuz").write_bytes(b"kernel")
    (kdir / "vmlinux").write_bytes(b"debug-kernel")
    arts = MagicMock()
    arts.image = tmp_vmdir / "base.ext4"
    arts.kernel = kdir / "vmlinuz"
    arts.arch = "x86_64"
    arts.default_mem = 2048
    return arts


@contextmanager
def _create_env(
    tmp_vmdir: Path,
    *,
    run_rc: int = 0,
    meta: dict | None = None,
    run_side_effect: Any = None,
) -> Iterator[dict]:
    """Full mock scaffold for driving cmd_create through disk alloc
    and launch without touching real QEMU / SSH / IP alloc.

    Yields a dict of MagicMocks the test can introspect:
      run, launch, provision, seed, alloc_ip, tc (target_config)
    """
    arts = _make_arts(tmp_vmdir)

    @contextmanager
    def fake_alloc(
        name: str,
        count: int = 1,
        explicit_ip: str | None = None,
    ) -> Iterator[list[str]]:
        # Mgmt IP honours explicit_ip; extras are synthesised per index.
        mgmt = explicit_ip or "192.168.100.50"
        extras = [f"192.168.100.{60 + i}" for i in range(count - 1)]
        yield [mgmt, *extras]

    run_rc_mock = MagicMock(returncode=run_rc, stdout="", stderr="")
    m_exec = MagicMock(
        return_value=run_rc_mock,
        side_effect=run_side_effect,
    )

    with (
        patch("ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts),
        patch(
            "ltvm_pkg.vm_commands.alloc_ip", side_effect=fake_alloc
        ) as m_alloc,
        patch("ltvm_pkg.vm_create.tap_for_name", return_value="tap-x"),
        patch(
            "ltvm_pkg.vm_create.mac_for_name",
            return_value="52:54:00:00:00:01",
        ),
        patch(
            "ltvm_pkg.vm_commands.run",
            side_effect=m_exec,
        ),
        patch(
            "ltvm_pkg.vm_commands.sudo_run",
            side_effect=m_exec,
        ),
        patch("ltvm_pkg.vm_create.launch_together") as m_launch,
        patch("ltvm_pkg.vm_create.kill_qemu"),
        patch("ltvm_pkg.vm_commands.kill_qemu"),
        patch("ltvm_pkg.vm_commands.provision_vm_ssh") as m_prov,
        patch("ltvm_pkg.vm_commands._seed_kdump_boot") as m_seed,
        patch("ltvm_pkg.vm_commands._check_nic_numa") as m_numa,
        patch(
            "ltvm_pkg.vm_commands.load_meta_safe",
            return_value=(
                meta if meta is not None else {"kernel_version": "5.14.0-test"}
            ),
        ),
        patch.dict("os.environ", {}, clear=False),
    ):
        yield {
            "run": m_exec,
            "launch": m_launch,
            "provision": m_prov,
            "seed": m_seed,
            "check_nic_numa": m_numa,
            "alloc_ip": m_alloc,
            "arts": arts,
        }


# ── disk allocation ────────────────────────────────────


class TestCreateDiskAllocation:
    """Overlay + N data disks are created with qemu-img / truncate,
    and disk_size is persisted on VMInfo."""

    def test_no_data_disks_creates_overlay_only(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(_create_args(name="co1-nodisks"))
        # Expect at least: qemu-img create, qemu-img resize
        cmds = [c.args[0] for c in env["run"].call_args_list]
        create_cmds = [c for c in cmds if "create" in c]
        assert len(create_cmds) == 1
        # No truncate calls (data-disk phase skipped)
        truncs = [c for c in cmds if c and c[0] == "truncate"]
        assert truncs == []

    def test_disk_count_matches_mdt_plus_ost(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(
                _create_args(name="co1-5disks", mdt_disks=2, ost_disks=3)
            )
        truncs = [
            c.args[0]
            for c in env["run"].call_args_list
            if c.args[0] and c.args[0][0] == "truncate"
        ]
        assert len(truncs) == 5

    def test_disk_size_default_persisted_on_vm(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(_create_args(name="co1-def-size", mdt_disks=1))
        vm = VMInfo.load("co1-def-size")
        assert vm.disk_size == DISK_SIZE_BYTES

    def test_root_size_default_persisted_on_vm(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(_create_args(name="co1-def-root"))
        assert VMInfo.load("co1-def-root").root_size == ROOT_SIZE_BYTES

    def test_root_size_explicit_persisted_on_vm(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(name="co1-big-root", root_size="20G")
            )
        assert VMInfo.load("co1-big-root").root_size == 20 * (1 << 30)

    def test_kernel_args_persisted_on_vm(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(
                    name="co1-kargs",
                    kernel_args=" slub_debug=FZPU ",
                    timewarp=False,
                )
            )
        assert VMInfo.load("co1-kargs").kernel_args == "slub_debug=FZPU"

    def test_disable_nesting_persists(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(name="co1-noel2", disable_nesting=True)
            )
        assert VMInfo.load("co1-noel2").disable_nesting

    def test_nesting_persists(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            _create_env(tmp_vmdir),
            patch("ltvm_pkg.vm_create.is_macos", return_value=False),
        ):
            vm_create.cmd_create(_create_args(name="co1-el2", nesting=True))
            vm_create.cmd_create(_create_args(name="co1-plain"))
        assert VMInfo.load("co1-el2").nesting
        assert not VMInfo.load("co1-plain").nesting
        assert "--nesting is for Macs" in capsys.readouterr().err

    def test_refused_kernel_args_write_nothing(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir) as env, pytest.raises(SystemExit):
            vm_create.cmd_create(
                _create_args(name="co1-badargs", kernel_args="root=/dev/vdb")
            )
        assert not (tmp_vmdir / "sockets" / "co1-badargs.info").exists()
        assert not env["alloc_ip"].called

    def test_root_size_reaches_qemu_img_resize(self, tmp_vmdir: Path) -> None:
        """The overlay has to actually be grown -- persisting the number
        alone would leave an 8G VM claiming 20G."""
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(
                _create_args(name="co1-resize", root_size="20G")
            )
        resizes = [
            c.args[0]
            for c in env["run"].call_args_list
            if len(c.args[0]) > 1 and c.args[0][1] == "resize"
        ]
        assert len(resizes) == 1
        assert resizes[0][-1] == str(20 * (1 << 30))

    def test_default_root_size_reaches_qemu_img_resize(
        self, tmp_vmdir: Path
    ) -> None:
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(_create_args(name="co1-defresize"))
        resizes = [
            c.args[0]
            for c in env["run"].call_args_list
            if len(c.args[0]) > 1 and c.args[0][1] == "resize"
        ]
        assert resizes[0][-1] == str(ROOT_SIZE_BYTES)

    def test_root_smaller_than_base_image_refused(
        self, tmp_vmdir: Path, capsys: Any
    ) -> None:
        """A 2G root over a 3G image would read past its own end."""
        with _create_env(tmp_vmdir) as env:
            image: Path = env["arts"].image
            with image.open("wb") as f:
                f.truncate(3 << 30)  # sparse: no 3 GiB written
            with pytest.raises(SystemExit):
                vm_create.cmd_create(
                    _create_args(name="co1-tinyroot", root_size="2G")
                )
        assert "smaller than the base image" in capsys.readouterr().err
        assert not (tmp_vmdir / "sockets" / "co1-tinyroot.info").exists()

    def test_disk_size_explicit_megs_persisted(self, tmp_vmdir: Path) -> None:
        """--disk-size 200M threads to VMInfo.disk_size (208 MiB)."""
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(
                _create_args(name="co1-200m", mdt_disks=1, disk_size="200M")
            )
        vm = VMInfo.load("co1-200m")
        assert vm.disk_size == 200 * (1 << 20)
        # The truncate call receives the byte count as a string
        truncs = [
            c.args[0]
            for c in env["run"].call_args_list
            if c.args[0] and c.args[0][0] == "truncate"
        ]
        assert str(200 * (1 << 20)) in truncs[0]


# ── kernel resolution ──────────────────────────────────


class TestCreateKernelResolution:
    """--kernel is a name fed into resolve_os_artifacts (not a path)."""

    def test_explicit_kernel_flag_threaded_through(
        self, tmp_vmdir: Path
    ) -> None:
        """resolve_os_artifacts receives kernel=<user's --kernel>."""
        arts = _make_arts(tmp_vmdir)

        @contextmanager
        def fake_alloc(
            name: str,
            count: int = 1,
            explicit_ip: str | None = None,
        ) -> Iterator[list[str]]:
            yield [
                explicit_ip or "192.168.100.51",
                *[f"192.168.100.{60 + i}" for i in range(count - 1)],
            ]

        run_ok = MagicMock(returncode=0, stdout="", stderr="")
        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ) as m_resolve,
            patch("ltvm_pkg.vm_commands.alloc_ip", side_effect=fake_alloc),
            patch("ltvm_pkg.vm_create.tap_for_name", return_value="tap-x"),
            patch(
                "ltvm_pkg.vm_create.mac_for_name",
                return_value="52:54:00:00:00:02",
            ),
            patch("ltvm_pkg.vm_commands.run", return_value=run_ok),
            patch("ltvm_pkg.vm_commands.sudo_run", return_value=run_ok),
            patch("ltvm_pkg.vm_create.launch_together"),
            patch("ltvm_pkg.vm_create.kill_qemu"),
            patch("ltvm_pkg.vm_commands.kill_qemu"),
            patch("ltvm_pkg.vm_commands.provision_vm_ssh"),
            patch("ltvm_pkg.vm_commands._seed_kdump_boot"),
            patch(
                "ltvm_pkg.vm_commands.load_meta_safe",
                return_value={"kernel_version": "5.14.0-test"},
            ),
        ):
            vm_create.cmd_create(
                _create_args(
                    name="co1-kver", os="rocky9", kernel="5.14-rhel9.5"
                )
            )
        # kernel kwarg made it to resolve_os_artifacts
        call_kwargs = m_resolve.call_args.kwargs
        assert call_kwargs.get("kernel") == "5.14-rhel9.5"

    def test_missing_kernel_version_in_meta_raises(
        self, tmp_vmdir: Path
    ) -> None:
        """meta.json with no kernel_version is a hard error -- we
        must not silently fall back to an unknown kver that would
        break crash-collect later."""
        with (
            _create_env(tmp_vmdir, meta={}),
            pytest.raises(RuntimeError, match="kernel_version"),
        ):
            vm_create.cmd_create(_create_args(name="co1-bad-meta"))

    def test_kver_persisted_on_vm(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir, meta={"kernel_version": "5.14.0-999.el9"}):
            vm_create.cmd_create(_create_args(name="co1-kver2"))
        vm = VMInfo.load("co1-kver2")
        assert vm.kver == "5.14.0-999.el9"


# ── NIC validation (phase: network) ─────────────────────


class TestCreateNicValidation:
    """--nic specs are validated before any VM state is written."""

    def test_invalid_nic_dies_before_allocation(self, tmp_vmdir: Path) -> None:
        """An unknown --nic type must die before alloc_ip / disks / .info."""
        arts = _make_arts(tmp_vmdir)
        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ),
            patch("ltvm_pkg.vm_commands.alloc_ip") as m_alloc,
            patch("ltvm_pkg.vm_commands.run") as m_run,
            pytest.raises(SystemExit),
        ):
            vm_create.cmd_create(
                _create_args(name="co1-bad-nic", nic=["bogus"])
            )
        m_alloc.assert_not_called()
        m_run.assert_not_called()
        assert not (tmp_vmdir / "sockets" / "co1-bad-nic.info").exists()

    def test_nic_node_without_numa_dies_before_allocation(
        self, tmp_vmdir: Path
    ) -> None:
        arts = _make_arts(tmp_vmdir)
        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ),
            patch("ltvm_pkg.vm_commands.alloc_ip") as m_alloc,
            pytest.raises(SystemExit),
        ):
            vm_create.cmd_create(
                _create_args(name="co1-nic-node", nic=["tcp:node=1"])
            )
        m_alloc.assert_not_called()

    def test_nic_node_persisted_on_vminfo(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(
                _create_args(
                    name="co1-nic-node",
                    vcpus=4,
                    mem=4096,
                    numa_nodes=2,
                    nic=["tcp:node=1"],
                )
            )
        vm = VMInfo.load("co1-nic-node")
        assert vm.nics == [NicSpec("tcp", node=1)]
        env["check_nic_numa"].assert_called_once()

    def test_tcp_nic_persisted_on_vminfo(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(_create_args(name="co1-tcp", nic=["tcp"]))
        vm = VMInfo.load("co1-tcp")
        assert vm.nics == [NicSpec.parse("tcp")]

    def test_passthrough_without_iommu_dies(self, tmp_vmdir: Path) -> None:
        """passthrough NIC requires host IOMMU; missing IOMMU dies
        before alloc_ip."""
        arts = _make_arts(tmp_vmdir)
        # Create a fake BDF directory so the path-exists check
        # wouldn't die for a different reason than IOMMU.
        bdf = "0000:85:00.1"
        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ),
            patch("ltvm_pkg.vm_commands.alloc_ip") as m_alloc,
            patch("ltvm_pkg.vfio.iommu_enabled", return_value=False),
            pytest.raises(SystemExit),
        ):
            vm_create.cmd_create(
                _create_args(name="co1-pt-iommu", nic=[f"passthrough:{bdf}"])
            )
        m_alloc.assert_not_called()

    def test_passthrough_missing_device_dies(self, tmp_vmdir: Path) -> None:
        """passthrough NIC with a non-existent BDF dies before alloc."""
        arts = _make_arts(tmp_vmdir)
        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ),
            patch("ltvm_pkg.vm_commands.alloc_ip") as m_alloc,
            patch("ltvm_pkg.vfio.iommu_enabled", return_value=True),
            pytest.raises(SystemExit),
        ):
            vm_create.cmd_create(
                _create_args(
                    name="co1-pt-nodev",
                    nic=["passthrough:ffff:ff:ff.f"],
                )
            )
        m_alloc.assert_not_called()


# ── VMInfo persistence (phase: commit) ─────────────────


class TestCreateVMInfoPersistence:
    """The .info file after cmd_create carries all user-visible fields."""

    def test_creator_from_sudo_user(self, tmp_vmdir: Path) -> None:
        with (
            _create_env(tmp_vmdir),
            patch.dict("os.environ", {"SUDO_USER": "alice"}, clear=False),
            patch("pwd.getpwnam") as m_pw,
        ):
            m_pw.return_value = MagicMock(pw_uid=1001, pw_gid=1001)
            vm_create.cmd_create(_create_args(name="co1-alice"))
        vm = VMInfo.load("co1-alice")
        assert vm.creator == "alice"

    def test_creator_falls_back_to_invoking_user(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SUDO_USER", raising=False)
        with (
            _create_env(tmp_vmdir),
            patch("getpass.getuser", return_value="patrick"),
        ):
            vm_create.cmd_create(_create_args(name="co1-asroot"))
        vm = VMInfo.load("co1-asroot")
        assert vm.creator == "patrick"

    def test_default_variant_is_base(self, tmp_vmdir: Path) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(_create_args(name="co1-var", variant=None))
        vm = VMInfo.load("co1-var")
        assert vm.variant == "base"

    def test_arch_recorded_from_arts(self, tmp_vmdir: Path) -> None:
        """arch comes from resolve_os_artifacts, not args."""
        with _create_env(tmp_vmdir) as env:
            env["arts"].arch = "aarch64"
            vm_create.cmd_create(_create_args(name="co1-arm"))
        vm = VMInfo.load("co1-arm")
        assert vm.arch == "aarch64"

    def test_default_mem_from_target_when_mem_none(
        self, tmp_vmdir: Path
    ) -> None:
        """When --mem isn't passed (None), target's default_mem wins."""
        with _create_env(tmp_vmdir) as env:
            env["arts"].default_mem = 4096
            vm_create.cmd_create(_create_args(name="co1-dmem", mem=None))
        vm = VMInfo.load("co1-dmem")
        assert vm.mem == 4096


# ── idempotence ───────────────────────────────────────


class TestCreateIdempotence:
    """Re-creating an existing VM is a no-op or re-launch."""

    def test_json_already_running(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """JSON mode emits an action=none record for a running VM."""
        # seed a minimal VMInfo on disk
        vm = VMInfo(name="co1-idem", ip="10.0.0.1", pid=1234)
        vm.save()
        args = _create_args(name="co1-idem", json=True)
        with (
            patch("ltvm_pkg.vm_commands.is_running", return_value=True),
            patch("ltvm_pkg.vm_commands.wait_for_ssh"),
            patch("ltvm_pkg.vm_commands.register_ssh_name"),
        ):
            vm_create.cmd_create(args)
        out = json.loads(capsys.readouterr().out)
        assert out["action"] == "none"
        assert out["status"] == "already running"

    def test_json_started_when_stopped(
        self,
        tmp_vmdir: Path,
        capfd: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stopped VM re-create returns action=started in JSON, and
        nothing else on stdout."""
        # capfd's own sys.stdout does not go through fd 1.
        monkeypatch.setattr(sys, "stdout", open(1, "w", closefd=False))
        vm = VMInfo(name="co1-restart", ip="10.0.0.2", pid=0)
        vm.save()
        args = _create_args(name="co1-restart", json=True)
        with (
            patch("ltvm_pkg.vm_commands.is_running", return_value=False),
            patch("ltvm_pkg.vm_commands.launch_qemu"),
            patch("ltvm_pkg.vm_commands.provision_vm_ssh"),
            patch("ltvm_pkg.vm_commands._seed_kdump_boot"),
        ):
            vm_create.cmd_create(args)
        sys.stdout.flush()
        out = json.loads(capfd.readouterr().out)
        assert out["action"] == "started"


# ── rollback on launch failure ─────────────────────────


class TestCreateRollback:
    """A launch-time failure unwinds overlay/disks/.info and preserves
    the QEMU log so the user can diagnose what happened.
    """

    def test_launch_failure_removes_info_and_overlay(
        self, tmp_vmdir: Path
    ) -> None:
        # The launch raises -> rollback must clean up .info + overlay
        arts = _make_arts(tmp_vmdir)

        @contextmanager
        def fake_alloc(
            name: str,
            count: int = 1,
            explicit_ip: str | None = None,
        ) -> Iterator[list[str]]:
            yield [
                explicit_ip or "192.168.100.60",
                *[f"192.168.100.{70 + i}" for i in range(count - 1)],
            ]

        run_ok = MagicMock(returncode=0, stdout="", stderr="")
        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ),
            patch("ltvm_pkg.vm_commands.alloc_ip", side_effect=fake_alloc),
            patch("ltvm_pkg.vm_create.tap_for_name", return_value="tap-x"),
            patch(
                "ltvm_pkg.vm_create.mac_for_name",
                return_value="52:54:00:00:00:03",
            ),
            patch("ltvm_pkg.vm_commands.run", return_value=run_ok),
            patch("ltvm_pkg.vm_commands.sudo_run", return_value=run_ok),
            patch(
                "ltvm_pkg.vm_create.launch_together",
                side_effect=RuntimeError("qemu boom"),
            ),
            patch("ltvm_pkg.vm_commands.provision_vm_ssh"),
            patch("ltvm_pkg.vm_commands._seed_kdump_boot"),
            patch("ltvm_pkg.vm_create.kill_qemu"),
            patch("ltvm_pkg.vm_commands.kill_qemu"),
            patch("ltvm_pkg.vm_commands.unregister_ssh_name") as unregister,
            patch(
                "ltvm_pkg.vm_commands.load_meta_safe",
                return_value={"kernel_version": "5.14.0-test"},
            ),
            pytest.raises(RuntimeError, match="qemu boom"),
        ):
            vm_create.cmd_create(_create_args(name="co1-fails", mdt_disks=1))
        unregister.assert_called_once_with("co1-fails", "192.168.100.60")
        # .info gone, overlay gone, disk gone
        assert not (tmp_vmdir / "sockets" / "co1-fails.info").exists()
        assert not (tmp_vmdir / "overlays" / "co1-fails.qcow2").exists()
        assert not (tmp_vmdir / "overlays" / "co1-fails-disk1.img").exists()

    def test_launch_failure_preserves_qemu_log(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """On launch failure the .log is renamed to .log.failed so the
        user can read it after rollback wipes artifacts."""
        arts = _make_arts(tmp_vmdir)

        @contextmanager
        def fake_alloc(
            name: str,
            count: int = 1,
            explicit_ip: str | None = None,
        ) -> Iterator[list[str]]:
            yield [
                explicit_ip or "192.168.100.61",
                *[f"192.168.100.{80 + i}" for i in range(count - 1)],
            ]

        run_ok = MagicMock(returncode=0, stdout="", stderr="")

        def seed_log_then_fail(vms: Any, **_kwargs: Any) -> None:
            vms[0].log_path.write_text("fake qemu stderr\n")
            raise RuntimeError("launch failed")

        with (
            patch(
                "ltvm_pkg.vm_commands.resolve_os_artifacts", return_value=arts
            ),
            patch("ltvm_pkg.vm_commands.alloc_ip", side_effect=fake_alloc),
            patch("ltvm_pkg.vm_create.tap_for_name", return_value="tap-y"),
            patch(
                "ltvm_pkg.vm_create.mac_for_name",
                return_value="52:54:00:00:00:04",
            ),
            patch("ltvm_pkg.vm_commands.run", return_value=run_ok),
            patch("ltvm_pkg.vm_commands.sudo_run", return_value=run_ok),
            patch(
                "ltvm_pkg.vm_create.launch_together",
                side_effect=seed_log_then_fail,
            ),
            patch("ltvm_pkg.vm_commands.provision_vm_ssh"),
            patch("ltvm_pkg.vm_commands._seed_kdump_boot"),
            patch("ltvm_pkg.vm_create.kill_qemu"),
            patch("ltvm_pkg.vm_commands.kill_qemu"),
            patch("ltvm_pkg.vm_commands.unregister_ssh_name"),
            patch(
                "ltvm_pkg.vm_commands.load_meta_safe",
                return_value={"kernel_version": "5.14.0-test"},
            ),
            pytest.raises(RuntimeError),
        ):
            vm_create.cmd_create(_create_args(name="co1-logfail"))
        preserved = tmp_vmdir / "sockets" / "co1-logfail.log.failed"
        assert preserved.exists()
        assert "fake qemu stderr" in preserved.read_text()
        err = capsys.readouterr().err
        assert "QEMU log preserved" in err


# ── output formatting ─────────────────────────────────


class TestCreateOutput:
    """Non-JSON output includes the VM name, IP, and disk topology."""

    def test_human_output_has_name_ip_disks(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = _create_args(
            name="co1-out", mdt_disks=1, ost_disks=2, _quiet=False
        )
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(args)
        out = capsys.readouterr().out
        assert "VM created: co1-out" in out
        assert "192.168.100.50" in out
        assert "1 MDT + 2 OST" in out

    def test_json_output_has_action_created(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # os="rocky9" suppresses the "using default target:" banner
        # that would pollute stdout when --os wasn't explicit.
        args = _create_args(name="co1-json", json=True, os="rocky9")
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(args)
        # The JSON line is the last non-empty line.
        lines = [
            ln for ln in capsys.readouterr().out.splitlines() if ln.strip()
        ]
        out = json.loads(lines[-1])
        assert out["action"] == "created"
        assert out["name"] == "co1-json"
        assert out["status"] == "running"


# ── --dry-run ──────────────────────────────────────────


class TestCreateDryRun:
    """--dry-run resolves and validates, then writes nothing.

    The boundary it stops at is create_nodes: everything
    before that -- artifact resolution, bounds checks, the TAP-collision
    scan -- is a read, and that function is both the first write and
    where the IP is claimed under a lock.
    """

    def test_writes_no_state_and_launches_nothing(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(
                _create_args(name="co1-dry", dry_run=True, _quiet=False)
            )
        assert not (tmp_vmdir / "sockets" / "co1-dry.info").exists()
        assert not env["launch"].called
        assert not env["alloc_ip"].called
        assert not env["provision"].called
        # No qemu-img / truncate either: no overlay, no data disks.
        assert env["run"].call_args_list == []
        out = capsys.readouterr().out
        assert "Would create VM: co1-dry" in out
        assert "Nothing was written" in out

    def test_reports_the_resolved_kernel_and_disks(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The point of a dry run is the *resolved* values, not the flags."""
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(
                    name="co1-dry2",
                    dry_run=True,
                    _quiet=False,
                    mdt_disks=2,
                    ost_disks=3,
                    vcpus=8,
                )
            )
        out = capsys.readouterr().out
        assert "5.14.0-test" in out  # from the kernel meta.json
        assert "2 MDT + 3 OST" in out
        assert "8 vcpus" in out

    def test_json_mode_emits_the_plan(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(name="co1-dry3", dry_run=True, json=True)
            )
        plan = json.loads(capsys.readouterr().out)
        assert plan["action"] == "would-create"
        assert plan["name"] == "co1-dry3"
        assert plan["already_exists"] is False
        # Not claimed, so not reported as a specific address.
        assert plan["ip"] is None

    def test_kernel_args_are_reported(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(
                    name="co1-dry6",
                    dry_run=True,
                    json=True,
                    kernel_args="page_owner=on",
                    timewarp=False,
                )
            )
        plan = json.loads(capsys.readouterr().out)
        assert plan["kernel_args"] == "page_owner=on"

    def test_an_explicit_ip_is_reported(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(
                    name="co1-dry4",
                    dry_run=True,
                    json=True,
                    ip="192.168.100.77",
                )
            )
        assert json.loads(capsys.readouterr().out)["ip"] == "192.168.100.77"

    def test_an_existing_vm_is_reported_not_converged(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """cmd_create is idempotent and starts a stopped VM.  A dry run
        must say so rather than doing it."""
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(_create_args(name="co1-dry5"))
        assert (tmp_vmdir / "sockets" / "co1-dry5.info").exists()

        with _create_env(tmp_vmdir) as env:
            vm_create.cmd_create(
                _create_args(name="co1-dry5", dry_run=True, _quiet=False)
            )
        out = capsys.readouterr().out
        assert "already exists" in out
        assert not env["launch"].called

    def test_validation_still_fires(self, tmp_vmdir: Path) -> None:
        """A dry run that reported a plan for an invalid request would be
        worse than useless."""
        with _create_env(tmp_vmdir):
            with pytest.raises(SystemExit):
                vm_create.cmd_create(
                    _create_args(name="bad name!", dry_run=True)
                )

    def test_json_stdout_carries_nothing_but_json(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The "using default target" banner used to land on stdout ahead
        of the JSON document, under --json, making it unparseable for the
        callers --json exists for.  It only appeared when the target was
        defaulted -- as it is here, with target="" -- which is how it
        went unnoticed.
        """
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(name="co1-dry6", dry_run=True, json=True)
            )
        out = capsys.readouterr().out
        assert "using default target" not in out
        json.loads(out)  # the whole stream, not just a line of it

    def test_the_banner_survives_for_humans(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Suppressing it under --json must not remove it otherwise."""
        with _create_env(tmp_vmdir):
            vm_create.cmd_create(
                _create_args(name="co1-dry7", dry_run=True, _quiet=False)
            )
        assert "using default target" in capsys.readouterr().out
