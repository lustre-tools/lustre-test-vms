"""Tests for the whpx backend: Windows QEMU started from WSL2."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    admission,
    bridge_addresses,
    disk_reserve,
    guest_reclaim,
    host_dump,
    host_memory,
    l3_bind,
    launch_hold,
    mem_packing,
    mem_pool,
    mem_snapshot,
    page_reporting,
    qemu_run,
    qmp,
    suite_shape,
    vcpu_pin,
    vm_commands,
    vm_launch,
    whpx,
    whpx_create,
    whpx_launch,
    whpx_placement,
    whpx_qmp,
    whpx_report,
    whpx_snapshot,
    whpx_state,
)
from ltvm_pkg.findings import ADVICE
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo
from ltvm_pkg.whpx_state import State
from tests.conftest import _returns
from tests.settled import settled


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """VM_DIR and a WHPX store under tmp_path on a simulated Linux host."""
    for module in (admission, guest_reclaim, host_memory, vm_launch):
        monkeypatch.setattr(module, "is_macos", lambda: False)
    sockets = tmp_path / "sockets"
    sockets.mkdir()
    (tmp_path / "overlays").mkdir()
    monkeypatch.setattr("ltvm_pkg.vm_state.VM_DIR", tmp_path)
    monkeypatch.setattr("ltvm_pkg.vm_state.SOCKETS", sockets)
    monkeypatch.setattr("ltvm_pkg.vm_state.OVERLAYS", tmp_path / "overlays")
    root = tmp_path / "store"
    (root / "overlays").mkdir(parents=True)
    monkeypatch.setenv("LTVM_WHPX_STORE", str(root))
    monkeypatch.setenv("LTVM_WHPX_QEMU", "/mnt/c/qemu")
    monkeypatch.delenv("LTVM_BACKEND", raising=False)
    monkeypatch.delenv("LTVM_WHPX_RAM_DIR", raising=False)
    return root


@pytest.fixture
def unprivileged_network(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(whpx, "_store_helper_user", _returns(None))
    monkeypatch.setattr(whpx, "_relay_is_privileged", _returns(False))


def _vm(**kw: Any) -> VMInfo:
    fields: dict[str, Any] = {
        "name": "co1-single",
        "ip": "192.168.100.50",
        "mac": "AA:FC:00:01:02:03",
        "arch": "x86_64",
        "backend": "whpx",
    }
    fields.update(kw)
    names = {f.name for f in dataclasses.fields(State)} & set(fields)
    state = State(**{name: fields.pop(name) for name in names})
    return VMInfo(backend_state=state, **fields)


class TestPaths:
    def test_win_path(self) -> None:
        assert whpx.win_path("/mnt/c/ltvm/a b/x.qcow2") == "C:/ltvm/a b/x.qcow2"
        assert whpx.win_path(Path("/mnt/d")) == "D:/"

    def test_copy_uses_windows_paths(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        calls: list[tuple[str, ...]] = []

        def host_tool(*args: str) -> str:
            calls.append(args)
            return ""

        monkeypatch.setattr(whpx, "_host_tool", host_tool)
        assert whpx.copy_snapshot_disk(
            Path("/mnt/c/ltvm/data disk"), Path("/mnt/c/ltvm/copy")
        )
        assert not whpx.copy_snapshot_disk(
            Path("/mnt/c/ltvm/data disk"), tmp_path / "copy"
        )
        assert calls == [("copy", "C:/ltvm/data disk", "C:/ltvm/copy")]

    def test_win_path_refuses_a_linux_path(self) -> None:
        with pytest.raises(whpx.WhpxError, match="not on a Windows drive"):
            whpx.win_path("/opt/qemu-vms/overlays/x.qcow2")

    def test_windows_args_rewrites_only_file_options(self) -> None:
        args = [
            "-drive",
            "id=rootfs,file=/mnt/c/s/o/a.qcow2,format=qcow2,if=none",
            "-append",
            "root=/dev/vda profile=/mnt/c/x",
            "-chardev",
            "file,id=c0,path=/tmp/x",
        ]
        out = whpx.windows_args(args)
        assert out[1] == "id=rootfs,file=C:/s/o/a.qcow2,format=qcow2,if=none"
        assert out[3] == args[3]
        assert out[5] == args[5]

    def test_backing_ref_is_relative(self, store: Path) -> None:
        vm = _vm()
        image = store / "images" / "base.qcow2"
        assert whpx.backing_ref(vm, str(image)) == "../images/base.qcow2"

    def test_overlay_and_disks_are_in_the_store(self, store: Path) -> None:
        vm = _vm(mdt_disks=1)
        assert vm.overlay_path == store / "overlays" / "co1-single.qcow2"
        assert vm.disk_path(1).parent == store / "overlays"
        native = _vm(backend="")
        assert native.overlay_path.parent.name == "overlays"
        assert store not in native.overlay_path.parents


class TestFastCores:
    @pytest.fixture
    def topology_cache(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[Path]:
        boot = store / "boot-id"
        boot.write_text("boot-one\n")
        monkeypatch.setattr(whpx_placement, "_BOOT_ID", boot)
        whpx_placement.topology.cache_clear()
        yield boot
        whpx_placement.topology.cache_clear()

    def test_pin_off(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_PIN", "off")
        assert whpx.fast_core_mask() == 0

    def test_process_mask_uses_windows_helper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = []

        def helper(*args: str, timeout: float, build: bool) -> str:
            calls.append((args, timeout, build))
            return ""

        def unexpected(*args: Any, **kwargs: Any) -> None:
            pytest.fail("process affinity fell back to PowerShell")

        monkeypatch.setattr(whpx, "_host_tool", helper)
        monkeypatch.setattr(whpx, "powershell", unexpected)
        whpx_placement.set_process_affinity(4321, 1 << 63 | 3)
        assert calls == [(("affinity", "4321", "8000000000000003"), 10, False)]

    def test_mask_is_cached_until_reboot(
        self, topology_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mixed = "node 0\ncpu 0 0 0 0 0 1\ncpu 0 1 0 0 0 1\ncpu 0 2 2 0 0 0\n"
        uniform = "node 0\ncpu 0 0 0 0 0 0\ncpu 0 1 0 0 0 0\n"
        monkeypatch.setattr(whpx, "powershell", _returns(mixed))
        assert whpx.fast_core_mask() == 3
        monkeypatch.setattr(whpx, "powershell", _returns(uniform))
        whpx_placement.topology.cache_clear()
        assert whpx.fast_core_mask() == 3
        topology_cache.write_text("boot-two\n")
        whpx_placement.topology.cache_clear()
        assert whpx.fast_core_mask() == 0

    def test_no_group_zero_mask_on_multi_group_host(
        self, topology_cache: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mixed = "node 0\ncpu 0 0 0 0 0 1\ncpu 0 1 1 0 0 0\ncpu 1 0 0 0 0 1\n"
        monkeypatch.setattr(whpx, "powershell", _returns(mixed))
        assert whpx.fast_core_mask() == 0


class TestAccel:
    def test_keeps_configured_options(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_ACCEL_OPTIONS", "hyperv=off")
        assert whpx.accel() == "whpx,hyperv=off,snapshot=auto"
        assert (
            whpx.accel(disable_nesting=True)
            == "whpx,hyperv=off,snapshot=auto,nested-virt=off"
        )


class TestQmpAddress:
    def test_saved_tls_port_wins_over_later_environment(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(
            qmp_port=44180,
            qmp_tls=".co1-single.qmp-test",
        )
        vm.save()
        monkeypatch.setenv("LTVM_WHPX_QMP_BASE", "50200")
        assert whpx.qmp_address(vm.socket_path) == whpx_qmp.Address(
            44180, vm.socket_path.parent / ".co1-single.qmp-test"
        )
        assert whpx.qmp_address(
            host_dump.watch_socket(vm.name)
        ) == whpx_qmp.Address(
            44480, vm.socket_path.parent / ".co1-single.qmp-test"
        )
        assert (
            VMInfo.load(vm.name).backend_state.qmp_tls
            == vm.backend_state.qmp_tls
        )

    def test_refuses_old_launch_record(self, store: Path) -> None:
        vm = _vm()
        vm.info_path.write_text("IP=192.168.100.50\nBACKEND=whpx\n")
        with pytest.raises(
            whpx.WhpxError, match="Stop the affected WHPX guests"
        ):
            whpx.qmp_address(vm.socket_path)

    def test_native_vm_keeps_its_socket(self, store: Path) -> None:
        vm = _vm(backend="")
        vm.info_path.write_text("IP=192.168.100.50\nBACKEND=\n")
        assert whpx.qmp_address(vm.socket_path) is None

    def test_no_info(self, store: Path) -> None:
        assert whpx.qmp_address(_vm().socket_path) is None
        assert whpx.qmp_address(Path("/nowhere/x.watch.sock")) is None

    def test_base_from_the_environment(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_QMP_BASE", "50000")
        assert whpx.qmp_port(_vm(ip="192.168.100.7")) == 50007


class TestVmProblem:
    def test_plain_vm_is_fine(self, store: Path) -> None:
        assert whpx.vm_problem(_vm(mdt_disks=1, ost_disks=2)) is None

    def test_a_kernel_that_needs_an_initramfs_is_refused(
        self, store: Path, tmp_path: Path
    ) -> None:
        """WHPX guests are not passed one, and would panic at boot."""
        kernel = tmp_path / "vmlinuz"
        kernel.write_bytes(b"k")
        (tmp_path / "meta.json").write_text('{"kernel_version": "5.14.0-1"}')
        vm = _vm(kernel=str(kernel))
        assert whpx.vm_problem(vm) is None
        initrd = tmp_path / "initramfs-5.14.0-1.img"
        initrd.write_bytes(b"i")
        assert str(initrd) in (whpx.vm_problem(vm) or "")

    @pytest.mark.parametrize(
        ("fields", "why"),
        [
            ({"arch": "riscv64"}, "does not support riscv64 guests"),
            ({"shmrdma": "x"}, "Windows named pipe"),
            ({"disk_dir": "/home/me/disks"}, "not on a Windows drive"),
            ({"nics": [NicSpec(type="o2ib")]}, "no o2ib NICs"),
            (
                {"nics": [NicSpec.parse("passthrough:0000:04:00.0")]},
                "requires a VPCI device backend in QEMU",
            ),
        ],
    )
    def test_refusals(
        self, store: Path, fields: dict[str, Any], why: str
    ) -> None:
        problem = whpx.vm_problem(_vm(**fields))
        assert problem and why in problem

    def test_aarch64_selects_tcg_and_its_own_binary(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(arch="aarch64", disable_nesting=True)
        assert whpx.vm_problem(vm) is None
        monkeypatch.setenv("LTVM_WHPX_QEMU", str(store))
        monkeypatch.setenv("LTVM_WHPX_ACCEL_OPTIONS", "snapshot=off")
        assert whpx.qemu_binary(vm.arch) == str(
            store / "qemu-system-aarch64.exe"
        )
        assert mem_snapshot.effective_of(vm)["accel"] == "tcg"
        assert (
            mem_snapshot.effective_of(vm)["machine"] == "virt,gic-version=max"
        )
        assert mem_snapshot.unsupported(vm) == []

    def test_create_checks_arm_bundle_before_disk_allocation(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(vm_commands, "SOCKETS", store.parent / "sockets")
        monkeypatch.setattr(vm_commands, "_handle_existing_vm", _returns(False))
        monkeypatch.setattr(
            vm_commands, "_validate_create_bounds", _returns(([], []))
        )
        monkeypatch.setattr(vm_commands, "check_tap_collision", _returns())
        monkeypatch.setattr(vm_commands, "_check_root_size_fits", _returns())
        monkeypatch.setattr(
            vm_commands,
            "_resolve_os_and_kernel",
            _returns(
                (
                    SimpleNamespace(arch="aarch64"),
                    "root.ext4",
                    "Image",
                    "5.14",
                    "rocky9-64k",
                    "base",
                )
            ),
        )
        monkeypatch.setattr(whpx, "host_problem", _returns())
        _bundle(store, whpx.REQUIRED_QEMU_FEATURES - {"aarch64-tcg"})
        monkeypatch.setenv("LTVM_WHPX_QEMU", str(whpx.bundled_qemu_dir()))
        with pytest.raises(SystemExit):
            vm_commands.cmd_create(
                argparse.Namespace(
                    name="co1-single", backend="whpx", json=False
                )
            )
        assert (
            "missing required features: aarch64-tcg" in capsys.readouterr().err
        )

    @pytest.mark.parametrize(
        ("backend", "arch", "exe"),
        [
            ("whpx", "x86_64", "/mnt/c/qemu/qemu-system-x86_64.exe"),
            ("whpx", "aarch64", "/mnt/c/qemu/qemu-system-aarch64.exe"),
            ("native", "x86_64", ""),
        ],
    )
    def test_create_records_the_machine_type_of_the_qemu_it_uses(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        backend: str,
        arch: str,
        exe: str,
    ) -> None:
        asked = []

        def newest(arch: str, qemu: str = "") -> str:
            asked.append((arch, qemu))
            return "typed"

        monkeypatch.setattr(vm_commands, "newest_machine", newest)
        monkeypatch.setattr(
            vm_commands,
            "alloc_ip",
            lambda *_a, **_kw: nullcontext(["192.168.100.5"]),
        )
        monkeypatch.setattr(vm_commands, "_create_disks", _returns(False))
        for name in ("base_image", "check_vm"):
            monkeypatch.setattr(whpx_create, name, _returns(""))
        args = argparse.Namespace(
            name="co1-x",
            vcpus=1,
            mem=512,
            mdt_disks=0,
            ost_disks=0,
            owner_id=None,
            backend=backend,
        )
        vm_commands._allocate_and_persist_vm(
            args,
            store.parent / "sockets" / "co1-x.info",
            "tap-x",
            "52:54:00:00:00:01",
            SimpleNamespace(arch=arch),
            "root.ext4",
            "vmlinuz",
            "5.14",
            "rocky9",
            "",
            "base",
            [],
            1 << 20,
            1 << 30,
        )
        assert VMInfo.load("co1-x").machine == "typed"
        assert asked == [(arch, exe)]

    @pytest.mark.parametrize("nic_type", ["tcp", "softroce"])
    def test_stream_nic_is_supported(self, store: Path, nic_type: str) -> None:
        assert whpx.vm_problem(_vm(nics=[NicSpec(type=nic_type)])) is None

    @pytest.mark.parametrize(
        ("fields", "message"),
        [
            ({"shmrdma": "auto"}, None),
            ({"shmrdma": "/tmp/rdma.sock"}, "Windows named pipe"),
            (
                {"nics": [NicSpec.parse("shmnet:/tmp/net.sock")]},
                "Windows named pipe",
            ),
            ({"nics": [NicSpec.parse("shmnet")], "p2pmem": "64M"}, None),
        ],
    )
    def test_windows_daemon_limits(
        self,
        store: Path,
        fields: dict[str, Any],
        message: str | None,
    ) -> None:
        why = whpx.vm_problem(_vm(**fields))
        if message is None:
            assert why is None
        else:
            assert why and message in why

    def test_windows_shared_features(self, store: Path) -> None:
        vm = _vm(
            shmrdma="auto",
            numa_nodes=8,
            vcpus=8,
            nics=[
                NicSpec.parse("shmnet:socket=//./pipe/test-backend,queues=2")
            ],
            p2pmem="64M:near=eth0",
        )
        assert whpx.vm_problem(vm) is None
        assert whpx.shmrdma_pipe(vm.nics[0].socket) == r"\\.\pipe\test-backend"
        vm.numa_nodes = 25
        assert "at most 24" in (whpx.vm_problem(vm) or "")

    def test_windows_link_rules_follow_each_nics_pipe(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import shmlink

        vm = _vm(
            shmrdma="auto",
            nics=[NicSpec.parse("shmnet:socket=//./pipe/net")],
        )
        vm.save()
        exe = Path("/mnt/c/windows-bundle-at-launch/shmrdmad.exe")
        whpx_state.record_launch(
            vm,
            100,
            300,
            windows_pid=200,
            qmp_port=44050,
            shm_client=str(exe),
            shm_pipe=r"\\.\pipe\rdma",
        )
        monkeypatch.setenv("LTVM_WHPX_QEMU", "/mnt/c/different-bundle")
        vm = VMInfo.load(vm.name)
        eth1 = shmlink.link_of(vm, "eth1")
        replies = {
            r"\\.\pipe\rdma": f"link ip={vm.ip} down=1\nok\n",
            r"\\.\pipe\net": f"link mac={eth1.mac} delay_ms=3\nok\n",
        }

        def request(client: Path, pipe: str, line: str, timeout: float) -> str:
            assert client == exe
            assert line == "list"
            return replies[pipe]

        monkeypatch.setattr(whpx, "shmrdma_request", request)
        rules = shmlink.rules(vm)
        assert set(rules) == {"eth0", "eth1"}
        assert rules["eth0"]["down"] == "1"
        assert rules["eth1"]["delay_ms"] == "3"

    def test_disk_dir_on_a_windows_drive(self, store: Path) -> None:
        assert whpx.vm_problem(_vm(disk_dir="/mnt/d/disks")) is None


class TestPlacement:
    @pytest.fixture
    def topology(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            whpx_placement,
            "topology",
            _returns(
                (
                    0,
                    [
                        whpx_placement.Cpu(0, 0, 0, 0, 0),
                        whpx_placement.Cpu(0, 1, 0, 0, 0),
                        whpx_placement.Cpu(0, 2, 2, 0, 0),
                        whpx_placement.Cpu(0, 3, 2, 0, 0),
                        whpx_placement.Cpu(0, 4, 4, 1, 0),
                        whpx_placement.Cpu(0, 5, 5, 1, 0),
                    ],
                )
            ),
        )
        monkeypatch.setattr(whpx_placement, "_busy", _returns({}))
        monkeypatch.setattr(whpx, "fast_core_mask", _returns(0xF))

    def test_single_host_node(self, topology: None) -> None:
        assert whpx.vm_problem(_vm(host_node=0)) is None
        why = whpx.vm_problem(_vm(host_node=1))
        assert why and "no supported NUMA node 1" in why

    def test_multi_node_memory_preference(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cpus = [
            whpx_placement.Cpu(0, 0, 0, 0, 0),
            whpx_placement.Cpu(1, 0, 0, 1, 2),
        ]
        monkeypatch.setattr(whpx_placement, "topology", _returns((2, cpus)))
        vm = _vm(host_node=2)
        assert whpx.vm_problem(vm) is None
        assert "no supported NUMA node 1" in (
            whpx.vm_problem(_vm(host_node=1)) or ""
        )
        assert whpx.machine(vm) == "q35,memory-backend=ram0"
        assert whpx.machine(_vm(host_node=2, numa_nodes=2)) == "q35"
        args = qemu_run.smp_args(
            4,
            1024,
            2,
            shared=True,
            host_node=2,
            host_policy="preferred",
            shared_backend="memory-backend-win32-shared",
        )
        assert [arg for arg in args if arg.startswith("memory-backend-")] == [
            "memory-backend-win32-shared,id=numa0,size=512M,share=on,host-nodes=2,policy=preferred",
            "memory-backend-win32-shared,id=numa1,size=512M,share=on,host-nodes=2,policy=preferred",
        ]

    def test_smt_placement_and_efficiency_cores(
        self, topology: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(vcpu_pin, "held_cpus", _returns(set()))
        assert whpx_placement.plan_for(_vm(pin=True, vcpus=2)) == (
            vcpu_pin.Plan((0, 2), (1, 3), 0)
        )
        monkeypatch.setattr(vcpu_pin, "held_cpus", _returns({1}))
        assert whpx_placement.plan_for(_vm(pin=True, vcpus=2)) == (
            vcpu_pin.Plan((2, 4), (3,), 0)
        )

    def test_l3_placement(
        self, topology: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(l3_bind, "group_load", _returns([4, 0]))
        assert whpx_placement.plan_for(
            _vm(pin=False, l3_bind=True, vcpus=2)
        ) == (l3_bind.Choice((4, 5), 0))
        assert whpx_placement.plan_for(_vm(pin=False, l3_bind=False)) is None

    def test_l3_uses_cache_relationships_across_processor_groups(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        result = whpx_placement._parse_topology(
            "node 2\ncpu 0 0 0 16 0 0\ncpu 1 0 0 16 0 0\ncpu 1 1 1 32 2 0\n"
        )
        monkeypatch.setattr(whpx_placement, "topology", _returns(result))
        monkeypatch.setattr(l3_bind, "group_load", _returns([0, 0]))
        vm = _vm(pin=False, l3_bind=True, vcpus=2, windows_pid=34)
        plan = whpx_placement.plan_for(vm)
        assert plan == l3_bind.Choice((0, 64), 0)
        assert isinstance(plan, l3_bind.Choice)
        monkeypatch.setattr(vcpu_pin, "_vcpu_threads", _returns([11, 12]))
        monkeypatch.setattr(VMInfo, "update_l3_cpus", _returns())
        scripts: list[str] = []

        def record(script: str, *, timeout: int) -> str:
            scripts.append(script)
            return ""

        monkeypatch.setattr(whpx, "powershell", record)
        assert whpx_placement.apply(vm, plan)
        assert "$tids = @(11,12)" in scripts[0]
        assert "$ownerPid = 34" in scripts[0]
        assert "$groups = @{0 =" in scripts[0] and "; 1 =" in scripts[0]
        assert "SetThreadSelectedCpuSetMasks" in scripts[0]
        assert "L3 group" in capsys.readouterr().out

    def test_no_cpu_placement_on_multi_group_host(
        self, topology: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cpus = [whpx_placement.Cpu(group, 0, 0, 0, 0) for group in (0, 1)]
        monkeypatch.setattr(whpx_placement, "topology", _returns((0, cpus)))
        assert whpx_placement.plan_for(_vm(pin=True)) is None


def test_store_lock_accepts_an_existing_read_only_file(store: Path) -> None:
    lock = store.parent / ".whpx-images.lock"
    lock.write_text("")
    lock.chmod(0o444)
    with whpx._lock("images"), lock.open() as peer:
        with pytest.raises(BlockingIOError):
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_image_conversion_releases_shared_prune_lock(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = store.parent / "base.ext4"
    source.touch()

    def convert(argv: list[str], **_kw: object) -> subprocess.CompletedProcess:
        with (store.parent / ".whpx-images.lock").open() as peer:
            fcntl.flock(peer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not list((store / "images").glob("*.qcow2"))
            Path(argv[-1]).write_bytes(b"converted")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(whpx.subprocess, "run", convert)
    cached = whpx.cached_image(source)
    assert cached.read_bytes() == b"converted"
    assert whpx._used_mark(cached).is_file()
    assert whpx.cached_image(source) == cached


class TestHostProblem:
    def test_needs_wsl2(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "is_wsl2", _returns(False))
        assert whpx.host_problem() == "the whpx backend needs WSL2"

    def test_store_must_be_on_a_windows_drive(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "is_wsl2", _returns(True))
        problem = whpx.host_problem()
        assert problem and "is not on a Windows drive" in problem

    def test_nat_explains_unreachable_listeners_at_start_and_in_doctor(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(whpx, "is_wsl2", _returns(True))
        monkeypatch.setattr(whpx, "networking_mode", _returns("nat"))
        monkeypatch.setattr(whpx, "site_default", _returns(True))
        message = (
            "Windows QMP and the switch uplink listen on Windows 127.0.0.1"
        )
        with pytest.raises(whpx.WhpxError, match=message):
            whpx_launch.prepare(_vm())
        (issue,), _, _ = settled(whpx_report.doctor([]))
        assert message in issue


def _bundle(
    store: Path, features: frozenset[str] = whpx.REQUIRED_QEMU_FEATURES
) -> Path:
    """A stand-in for ltvm's unpacked QEMU for Windows."""
    bundle = store / f"qemu-{whpx.QEMU_VERSION}"
    bundle.mkdir()
    for name in (
        "qemu-system-x86_64.exe",
        "qemu-system-aarch64.exe",
        "shmrdmad.exe",
    ):
        (bundle / name).touch()
    (bundle / "LTVM-QEMU").write_text(
        f"version=1\nbuild-id=test-build\nfeatures={' '.join(sorted(features))}\n"
    )
    return bundle


class TestQemuChoice:
    @pytest.fixture(autouse=True)
    def _no_site_qemu(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LTVM_WHPX_QEMU")

    def test_uses_the_pinned_bundle(self, store: Path) -> None:
        assert whpx.qemu_dir() == whpx.bundled_qemu_dir()
        assert not whpx.qemu_dir().exists()
        bundle = _bundle(store)
        whpx.ensure_qemu()
        assert whpx.qemu_dir() == bundle
        assert whpx.qemu_build_id() == "test-build"

    def test_accepts_a_compatible_local_build(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other = store / "local"
        _bundle(store).rename(other)
        monkeypatch.setenv("LTVM_WHPX_QEMU", str(other))
        whpx.ensure_qemu()
        assert whpx.qemu_dir() == other

    def test_local_build_reports_all_missing_features(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        local = _bundle(
            store, whpx.REQUIRED_QEMU_FEATURES - {"nmi", "snapshot"}
        )
        monkeypatch.setenv("LTVM_WHPX_QEMU", str(local))
        with pytest.raises(
            whpx.WhpxError, match="missing required features: nmi, snapshot"
        ):
            whpx.ensure_qemu()

    def test_refuses_unmarked_qemu(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bundle = _bundle(store)
        (bundle / "LTVM-QEMU").unlink()
        monkeypatch.setenv("LTVM_WHPX_QEMU", str(bundle))
        with pytest.raises(
            whpx.WhpxError, match="missing required features: aarch64-tcg"
        ):
            whpx.ensure_qemu()

    def test_fetch_checks_the_sum(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess
        import zipfile

        def curl(cmd: list[str], **_k: object) -> object:
            with zipfile.ZipFile(cmd[-1], "w") as z:
                z.writestr("qemu-system-x86_64.exe", "not the real one")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(whpx.subprocess, "run", curl)
        with pytest.raises(whpx.WhpxError, match="checksum mismatch"):
            whpx.ensure_qemu()
        assert not whpx.bundled_qemu_dir().exists()
        assert not list(store.glob(".qemu*"))

    def test_bundle_download_has_a_deadline_and_removes_partial_zip(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def curl(cmd: list[str], *, timeout: int, **_kw: Any) -> None:
            assert 0 < timeout <= 185
            assert cmd[cmd.index("--max-time") + 1] == "180"
            Path(cmd[-1]).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(cmd, timeout)

        monkeypatch.setattr(whpx.subprocess, "run", curl)
        with pytest.raises(whpx.WhpxError, match="download.*timed out"):
            whpx.ensure_qemu()
        assert list(store.iterdir()) == [store / "overlays"]

    def test_page_reporting_on_private_and_shared_ram(
        self, store: Path
    ) -> None:
        assert page_reporting.wanted(_vm())
        assert page_reporting.wanted(_vm(shmrdma="auto"))
        vm = _vm(guest_reclaim=True)
        assert guest_reclaim.wanted(vm)
        assert (
            guest_reclaim.kernel_args(vm) == f" {guest_reclaim.REPORTING_ORDER}"
        )
        assert not guest_reclaim.kernel_args(_vm(page_reporting=False))


class TestWindowsMemory:
    def test_disk_backing_requires_a_windows_directory(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_RAM_DIR", str(store))
        with pytest.raises(whpx.WhpxError, match="Windows directory"):
            whpx.file_ram_dir()
        monkeypatch.setattr(whpx, "on_windows_drive", _returns(True))
        assert whpx.file_ram_dir() == store

    def test_disk_backed_ram_keeps_startup_and_bar_commit(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx,
            "windows_memory",
            _returns(whpx.WindowsMemory(2700, 50000, 10000, 32000)),
        )
        monkeypatch.setattr(
            whpx.shutil,
            "disk_usage",
            _returns(SimpleNamespace(total=4096 << 20, free=4096 << 20)),
        )
        assert whpx.guest_memory_mb(1024, "", store) == 0
        assert whpx.guest_memory_mb(1024, "128M", store) == 128
        assert whpx.memory_shortfall([0, 0], ram_files=(store, 2048)) is None
        assert whpx.memory_shortfall([0, 128], ram_files=(store, 2048))
        verdict = whpx.memory_shortfall([0, 0], ram_files=(store, 4096))
        assert verdict == (
            f"{store} has 4096 MiB free; the guest RAM files need 4098 MiB",
            False,
        )

    def test_file_backed_ram_charges_resident_physical_ram(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx,
            "windows_memory",
            _returns(whpx.WindowsMemory(20000, 50000, 2800, 32000)),
        )
        monkeypatch.setattr(
            whpx.shutil,
            "disk_usage",
            _returns(SimpleNamespace(total=8192 << 20, free=8192 << 20)),
        )
        assert whpx.memory_shortfall([0], ram_files=(store, 1024)) is None
        verdict = whpx.memory_shortfall([0, 0], ram_files=(store, 2048))
        assert verdict is not None
        assert "2048 MiB for resident guest RAM" in verdict[0]
        assert verdict[1]

    def test_live_memory_sets_balloon_and_preserves_boot_size(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(mem=1024)
        vm.save()
        monkeypatch.setattr(vm_commands.vm_claim, "require", _returns(None))
        monkeypatch.setattr(qemu_run, "is_running", _returns(True))
        calls = []

        def qmp(path: Path, command: str, args: dict[str, int]) -> None:
            calls.append((path, command, args))

        monkeypatch.setattr(vm_commands, "qmp_execute", qmp)
        vm_commands.cmd_set(
            argparse.Namespace(name=vm.name, live=True, mem=768, vcpus=None)
        )
        assert calls == [(vm.socket_path, "balloon", {"value": 768 << 20})]
        assert VMInfo.load(vm.name).mem == 1024
        with pytest.raises(SystemExit):
            vm_commands.cmd_set(
                argparse.Namespace(
                    name=vm.name, live=True, mem=2048, vcpus=None
                )
            )
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "other", [{"mem": None}, {"vcpus": 4}, {"ksm": "off"}, {"kdump": "on"}]
    )
    def test_live_memory_accepts_no_other_change(
        self, capsys: pytest.CaptureFixture[str], other: dict[str, Any]
    ) -> None:
        args = {"name": "a", "live": True, "mem": 768, "vcpus": None, **other}
        with pytest.raises(SystemExit):
            vm_commands.cmd_set(argparse.Namespace(**args))
        assert "accepts no other changes" in capsys.readouterr().err

    def test_refuses_past_the_commit_limit(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx,
            "windows_memory",
            _returns(whpx.WindowsMemory(4000, 50000, 10000, 32000)),
        )
        verdict = whpx.memory_shortfall([2048])
        assert verdict is not None
        problem, fits_when_idle = verdict
        assert problem and "4000 MiB of commit free of 50000" in problem
        assert fits_when_idle
        assert whpx.memory_shortfall([1024]) is None
        assert whpx.memory_shortfall([1024, 1024]) is not None
        assert whpx.memory_shortfall([whpx.guest_memory_mb(1024, "1G")])

    def test_refuses_under_physical_pressure(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx,
            "windows_memory",
            _returns(whpx.WindowsMemory(20000, 50000, 1200, 32000)),
        )
        verdict = whpx.memory_shortfall([1024])
        assert verdict is not None and "1200 MiB of RAM available" in verdict[0]
        monkeypatch.setenv("LTVM_WHPX_AVAILABLE_RESERVE_MB", "800")
        assert whpx.memory_shortfall([1024]) is None

    def test_unavailable_memory_is_distinct_from_disabled_admission(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "windows_memory", _returns(None))
        assert whpx.memory_shortfall([2048]) == (
            "could not measure Windows commit or available memory",
            True,
        )
        monkeypatch.setattr(
            whpx,
            "windows_memory",
            _returns(whpx.WindowsMemory(10, 50000, 500, 32000)),
        )
        monkeypatch.setenv("LTVM_WHPX_COMMIT_CHECK", "off")
        assert whpx.memory_shortfall([2048]) is None

    def test_commit_from_windows_host_tool(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx, "_host_tool", _returns("2048000 4096000 512000 2048000\n")
        )
        assert whpx.windows_memory() == whpx.WindowsMemory(
            2000, 4000, 500, 2000
        )

    def test_commit_from_powershell(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unavailable(*args: str, **kwargs: Any) -> str:
            raise whpx.WhpxError("host tool unavailable")

        monkeypatch.setattr(whpx, "_host_tool", unavailable)
        monkeypatch.setattr(
            whpx, "powershell", _returns("2048000 4096000 512000 2048000\n")
        )
        assert whpx.windows_memory() == whpx.WindowsMemory(
            2000, 4000, 500, 2000
        )

    def test_working_set_by_windows_pid(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        out = (
            '"qemu-system-x86_64.exe","27608","Console","1","1,714,000 K"\n'
            '"qemu-system-x86_64.exe","5828","Console","1","512.000 K"\n'
        )
        monkeypatch.setattr(
            whpx.subprocess,
            "run",
            _returns(subprocess.CompletedProcess([], 0, out, "")),
        )
        whpx._working_sets.cache_clear()
        assert whpx.working_set_mb(_vm(windows_pid=27608)) == 1673
        assert whpx.working_set_mb(_vm(windows_pid=5828)) == 500
        assert whpx.working_set_mb(_vm(windows_pid=1)) is None
        assert whpx.working_set_mb(_vm()) is None
        whpx._working_sets.cache_clear()


def test_uplink_requires_relay_for_that_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        whpx, "_relay_running", lambda port, rev: (port, rev) == (44901, "new")
    )
    tap = tmp_path / "ltvm-whpx44901"
    tap.mkdir()
    carrier = tap / "carrier"
    carrier.write_text("1\n")
    assert whpx._uplink_up(44901, tap, "new")
    assert not whpx._uplink_up(44900, tap, "new")
    assert not whpx._uplink_up(44901, tap, "old")
    carrier.write_text("0\n")
    assert not whpx._uplink_up(44901, tap, "new")


def test_busy_switch_keeps_its_authenticated_relay(
    monkeypatch: pytest.MonkeyPatch, unprivileged_network: None
) -> None:
    guest_socket = "C:/store/guest/s"
    args = ["relay", "ltvm-whpx44900", "44900", "key", "switch.exe", "old"]
    monkeypatch.setattr(whpx, "win_path", _returns(guest_socket))
    monkeypatch.setattr(whpx, "_relay_process", _returns((456, args)))
    monkeypatch.setattr(whpx, "_listening", _returns(True))
    monkeypatch.setattr(
        whpx,
        "_switch_process",
        _returns((123, f"switch 44900 {guest_socket} key old")),
    )
    monkeypatch.setattr(
        whpx, "_network_guests", _returns((["current-guest"], []))
    )
    monkeypatch.setattr(
        whpx,
        "_uplink_up",
        lambda port, tap, rev: (
            (port, tap.name, rev) == (44900, "ltvm-whpx44900", "old")
        ),
    )
    assert whpx.ensure_network() == guest_socket


@pytest.mark.parametrize("mode", ["plain", "sudo", "root"])
def test_switch_helper_exec_uses_unprivileged_identity(
    store: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    argv = [str(store / "ltvm-taprelay"), "ltvm-whpx44900", "44900"]
    log = store / "relay.log"
    calls = []
    monkeypatch.setattr(
        whpx.os, "geteuid", _returns(1000 if mode == "plain" else 0)
    )
    monkeypatch.setattr(
        "ltvm_pkg.rootless.sudo_user",
        _returns(
            SimpleNamespace(pw_name="caller", pw_uid=1000, pw_gid=1000)
            if mode == "sudo"
            else None
        ),
    )
    monkeypatch.setattr(whpx.os, "getgrouplist", _returns([1000, 1234]))
    monkeypatch.setattr(
        whpx.subprocess, "Popen", lambda args, **kw: calls.append((args, kw))
    )

    if mode == "root":
        with pytest.raises(whpx.WhpxError, match="unprivileged.*user"):
            whpx._detached(argv, log)
        assert not calls
    else:
        whpx._detached(argv, log)
        [(args, kwargs)] = calls
        assert args == argv
        credentials = {
            k: v
            for k, v in kwargs.items()
            if k in ("user", "group", "extra_groups")
        }
        assert credentials == (
            {"user": 1000, "group": 1000, "extra_groups": [1000, 1234]}
            if mode == "sudo"
            else {}
        )


def test_network_refuses_an_existing_root_relay(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(whpx.os, "geteuid", _returns(1000))
    guest = store / "guest-socket"
    guest.touch()
    monkeypatch.setattr(whpx, "_guest_socket", _returns(guest))
    monkeypatch.setattr(whpx, "win_path", _returns("C:/store/guest/s"))
    monkeypatch.setattr(whpx, "_uplink_up", _returns(True))
    args = ["relay", "ltvm-whpx44900", "44900", "key", "switch.exe", "revision"]
    monkeypatch.setattr(whpx, "_relay_process", _returns((456, args)))
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda path: (
            "Uid:\t0\t0\t0\t0\n" if path == Path("/proc/456/status") else ""
        ),
    )
    with pytest.raises(
        whpx.WhpxError, match="Incompatible WHPX relay.*remove the old helper"
    ):
        whpx.ensure_network()


def test_network_refuses_an_existing_tcp_switch(
    monkeypatch: pytest.MonkeyPatch, unprivileged_network: None
) -> None:
    monkeypatch.setattr(whpx, "win_path", _returns("C:/store/guest/s"))
    monkeypatch.setattr(whpx, "_relay_process", _returns(None))
    monkeypatch.setattr(whpx, "_listening", _returns(True))
    monkeypatch.setattr(
        whpx, "_switch_process", _returns((123, "ltvm-vswitch.exe 44900"))
    )
    with pytest.raises(
        whpx.WhpxError, match="Incompatible WHPX switch.*remove the old helper"
    ):
        whpx.ensure_network()


def test_unreadable_live_guest_preserves_transport(
    store: Path, monkeypatch: pytest.MonkeyPatch, unprivileged_network: None
) -> None:
    vm = _vm(pid=4213)
    vm.save()
    monkeypatch.setattr(qemu_run, "is_running", _returns(True))
    read = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        if path == Path("/proc/4213/cmdline"):
            raise PermissionError("another user owns QEMU")
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(whpx, "win_path", _returns("C:/store/guest/s"))
    monkeypatch.setattr(whpx, "_listening", _returns(False))
    monkeypatch.setattr(whpx, "_relay_process", _returns(None))
    with pytest.raises(
        whpx.WhpxError, match="Cannot identify the WHPX network for co1-single"
    ):
        whpx.ensure_network()


def test_failed_switch_upgrade_cleans_up_partial_replacement(
    store: Path, monkeypatch: pytest.MonkeyPatch, unprivileged_network: None
) -> None:
    switch = (123, "ltvm-vswitch.exe 44900 C:/store/guest key 0123456789abcdef")
    relay = (
        456,
        [
            "relay",
            "ltvm-whpx44900",
            "44900",
            "key",
            "switch.exe",
            "0123456789abcdef",
        ],
    )
    monkeypatch.setattr(whpx, "_network_revision", _returns("fedcba9876543210"))
    guest = store / "guest"
    operations = []
    listening = iter((True, True))

    class Process:
        poll = _returns(None)

        def kill(self) -> None:
            operations.append("kill new switch")

        def wait(self) -> None:
            operations.append("reap new switch")

    def stop(port: int, existing: object, old_relay: object) -> None:
        assert (port, existing, old_relay) == (44900, switch, relay)
        operations.append("stop old helpers")

    def detach(args: list[str], _log: Path) -> Process:
        if args[0].endswith(".exe"):
            operations.append("start new switch")
            guest.touch()
            return Process()
        raise OSError("could not start replacement relay")

    monkeypatch.setattr(whpx, "_listening", lambda *_a, **_kw: next(listening))
    monkeypatch.setattr(whpx, "_switch_process", _returns(switch))
    monkeypatch.setattr(whpx, "_relay_process", _returns(relay))
    monkeypatch.setattr(whpx, "_network_guests", _returns(([], [])))
    monkeypatch.setattr(whpx, "_guest_socket", _returns(guest))
    monkeypatch.setattr(whpx, "win_path", _returns("C:/store/guest"))
    monkeypatch.setattr(whpx, "_relay_key", _returns(store / "key"))
    monkeypatch.setattr(whpx_qmp, "wsl_unc_path", _returns("key"))
    monkeypatch.setattr(whpx, "build_switch", _returns(store / "switch.exe"))
    monkeypatch.setattr(whpx, "build_relay", _returns(store / "relay"))
    monkeypatch.setattr(whpx, "_stop_previous_network", stop)
    monkeypatch.setattr(whpx, "_detached", detach)
    monkeypatch.setattr(whpx, "pin_switch", _returns())
    monkeypatch.setattr(whpx, "_set_uplink_tap", _returns())

    with pytest.raises(OSError, match="could not start replacement relay"):
        whpx.ensure_network()
    assert operations == [
        "stop old helpers",
        "start new switch",
        "kill new switch",
        "reap new switch",
    ]


class TestPruneStore:
    def test_interrupted_kernel_copy_is_removed(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = store / "vmlinuz"
        src.touch()

        def interrupt(_source: Path, destination: Path) -> None:
            destination.write_bytes(b"partial")
            raise KeyboardInterrupt

        monkeypatch.setattr(whpx.shutil, "copyfile", interrupt)
        with pytest.raises(KeyboardInterrupt):
            whpx.cached_kernel(src)
        assert list((store / "kernels").iterdir()) == []

    def test_cache_keys_distinguish_matching_artifact_names_and_stats(
        self, tmp_path: Path
    ) -> None:
        left = tmp_path / "a" / "vmlinuz"
        right = tmp_path / "b" / "vmlinuz"
        for path, data in ((left, b"first"), (right, b"other")):
            path.parent.mkdir()
            path.write_bytes(data)
            os.utime(path, ns=(0, 1500000000))
        assert whpx._cache_name(left, legacy=True) == whpx._cache_name(
            right, legacy=True
        )
        assert whpx._cache_name(left) != whpx._cache_name(right)
        alias = tmp_path / "alias"
        alias.symlink_to(left.parent, target_is_directory=True)
        assert whpx._cache_name(left) == whpx._cache_name(alias / "vmlinuz")

    def test_keeps_what_is_named_and_what_is_fresh(
        self, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import struct
        import time

        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", _returns(False))
        kernel = tmp_path / "vmlinuz"
        kernel.write_text("k")
        vm = _vm(kernel=str(kernel))
        vm.save()
        for d in ("images", "kernels"):
            (store / d).mkdir()
        used = store / "images" / "used.qcow2"
        old = store / "images" / "old.qcow2"
        fresh = store / "images" / "fresh.qcow2"
        mine = store / "kernels" / whpx._cache_name(kernel)
        gone = store / "kernels" / "vmlinuz-1-2"
        for f in (used, old, fresh, mine, gone):
            f.write_text("")
        name = b"../images/used.qcow2"
        header = b"QFI\xfb" + struct.pack(">IQI", 3, 104, len(name))
        vm.overlay_path.write_bytes(header.ljust(104, b"\0") + name)
        old_qemu = store / "qemu-0.0.0-1"
        old_qemu.mkdir()
        _bundle(store)
        now = time.time()
        mtime = used.stat().st_mtime_ns
        whpx._touch(used)
        assert used.stat().st_mtime_ns == mtime
        assert whpx.prune_store(now + 10) == []
        preview = whpx.clean_store(
            apply=False, now=now + 2 * whpx._PRUNE_GRACE_S
        )
        assert {entry.path for entry in preview} == {old, fresh, gone, old_qemu}
        assert old.exists() and old_qemu.exists()
        removed = whpx.prune_store(now + 2 * whpx._PRUNE_GRACE_S)
        assert sorted(removed) == sorted([old, fresh, gone, old_qemu])
        assert used.exists() and mine.exists()
        whpx._touch(old)
        old.write_text("")
        os.utime(old, (now - 7200, now - 7200))
        assert whpx.prune_store(now) == []
        assert whpx.bundled_qemu_dir().exists()


@pytest.mark.parametrize("packing", ["reserved", "measured", "pooled"])
def test_a_running_guest_takes_no_room_from_the_wsl_cgroups(
    store: Path, monkeypatch: pytest.MonkeyPatch, packing: str
) -> None:
    """Its RAM is in Windows; the process in WSL is a stub."""
    limit = mem_pool.Limit("/guests.slice", 8192, 6000)
    live = host_memory.LiveMemory(20000, limits=(limit,))
    settings = {
        "reserved": None,
        "measured": mem_packing.Packing(0.5, 1.0, 5.0),
        "pooled": mem_packing.Packing(0.5, 1.0, 5.0, mode="pooled"),
    }[packing]
    monkeypatch.setattr(mem_packing, "settings", _returns(settings))
    monkeypatch.setattr(mem_packing, "psi_some_avg10", _returns(None))
    monkeypatch.setattr(mem_pool, "PROC", store)
    monkeypatch.setattr(mem_pool, "cgroup_of", _returns("/guests.slice"))
    monkeypatch.setattr(mem_pool, "builds", _returns([]))
    monkeypatch.setattr(host_memory, "live_memory", _returns(live))
    monkeypatch.setattr(host_memory, "_read_meminfo_mb", _returns(32000))
    monkeypatch.setattr(admission, "resident_mb", _returns(10))

    def room(*vms: VMInfo) -> int:
        monkeypatch.setattr(admission, "_running_vms", lambda skip="": [*vms])
        found = admission.live_headroom()
        assert found is not None
        return found[0]

    empty = room()
    assert empty <= limit.room_mb
    assert room(_vm(mem=4096, pid=os.getpid())) == empty
    assert room(_vm(mem=4096, pid=os.getpid(), backend="")) < empty


class TestBridgeNics:
    """A WHPX guest's NICs are on the VM bridge, through its switch."""

    def _run(self, launcher: list[str], socket: str) -> None:
        argv = [
            *launcher,
            "-name",
            "theirs",
            "-append",
            "console=ttyS0 fc_ip=192.168.100.50 fc_nic_ips=10.0.0.5",
            "-netdev",
            whpx.netdev("net0", socket),
            "-device",
            "virtio-net-pci,netdev=net0,mac=AA:FC:00:01:02:03,romfile=",
            "-netdev",
            whpx.netdev("net1", socket),
            "-device",
            "virtio-net-pci,netdev=net1,mac=AA:FC:00:01:02:04,romfile=",
        ]
        pid = bridge_addresses.PROC / "100"
        pid.mkdir()
        (pid / "cmdline").write_text("\0".join(argv) + "\0")

    def test_a_running_guest_of_another_directory_is_seen(
        self, store: Path
    ) -> None:
        exe = whpx.qemu_binary()
        self._run(["/init", exe, exe], "C:/store/bin/switch-44900/s")
        assert bridge_addresses.running_nics() == {
            "aa:fc:00:01:02:03": "theirs",
            "aa:fc:00:01:02:04": "theirs",
        }
        assert bridge_addresses._booting_addresses(bridge_addresses.PROC) == {
            "192.168.100.50",
            "10.0.0.5",
        }
        with pytest.raises(bridge_addresses.AddressError, match="'theirs'"):
            bridge_addresses.refuse_running("MAC", ["aa:fc:00:01:02:03"])

    def test_a_native_fork_is_not_on_the_bridge(self, store: Path) -> None:
        self._run(["/usr/bin/qemu-system-x86_64"], "/run/user/1/fork/lan")
        assert bridge_addresses.running_nics() == {}


class TestBackendChoice:
    def test_default_store_is_private(
        self, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        assert whpx.store().is_relative_to(tmp_path_factory.getbasetemp())

    def test_default_is_native(self, store: Path) -> None:
        assert whpx_create.backend_for(argparse.Namespace()) == ""

    def test_flag(self, store: Path) -> None:
        args = argparse.Namespace(backend="whpx")
        assert whpx_create.backend_for(args) == "whpx"

    @pytest.mark.parametrize(
        "name", ["LTVM_FORK_SOURCE_RAM", "LTVM_FORK_SOURCE_NODES"]
    )
    def test_a_fork_template_is_never_whpx(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        name: str,
    ) -> None:
        monkeypatch.setenv(name, "/x")
        monkeypatch.setenv("LTVM_BACKEND", "whpx")
        native = argparse.Namespace(backend="native")
        assert whpx_create.backend_for(native) == ""
        with pytest.raises(SystemExit):
            whpx_create.backend_for(argparse.Namespace())
        assert "cannot be the source of forks" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("opts", "site", "backend"),
        [
            ([], "whpx", "whpx"),
            (["--backend", "native"], "whpx", ""),
            (["--backend=native", "--backend=whpx"], "", "whpx"),
            (["--mem", "2048"], "", ""),
        ],
    )
    def test_queue_options(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        opts: list[str],
        site: str,
        backend: str,
    ) -> None:
        monkeypatch.setenv("LTVM_BACKEND", site)
        assert whpx_create.backend_of_opts(opts) == backend

    @pytest.mark.parametrize(
        ("opts", "why"),
        [
            (["--shmrdma"], "shmrdma devices or NICs"),
            (["--nic=shmrdma"], "shmrdma devices or NICs"),
            (["--nic", "shmnet:net=tcp0"], "shmnet NICs"),
            (["--p2pmem=64M"], None),
            (["--ost-pi=type1"], "NVMe PI disks"),
        ],
    )
    def test_queue_snapshots_refuse_what_the_windows_daemon_cannot_save(
        self, store: Path, opts: list[str], why: str | None
    ) -> None:
        spec = {"kind": "single", "mdts": 1, "osts": 2}
        cfg = {"create_opts": ["--backend=whpx", *opts]}
        got = suite_shape.snapshot_shape_refusal(cfg, spec)
        assert got is None if why is None else why in str(got)

    def test_site_default_and_its_override(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_BACKEND", "whpx")
        assert whpx_create.backend_for(argparse.Namespace()) == "whpx"
        native = argparse.Namespace(backend="native")
        assert whpx_create.backend_for(native) == ""
        # A cluster names what its nodes would not choose by themselves.
        assert whpx_create.node_option("") == "native"
        assert whpx_create.node_option("whpx") == "whpx"
        monkeypatch.delenv("LTVM_BACKEND")
        assert whpx_create.node_option("") is None

    def test_site_config(
        self, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conf = tmp_path / "ltvm.conf"
        conf.write_text("[whpx]\ndefault = whpx\nswitch_port = 45001\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        assert whpx.site_default()
        assert whpx.switch_port() == 45001

    def test_backend_survives_save_and_load(self, store: Path) -> None:
        vm = _vm()
        vm.save()
        assert VMInfo.load("co1-single").backend == "whpx"

    def test_saved_store_and_port_take_priority_over_caller_settings(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(
            store=str(store),
            qmp_port=44123,
            qmp_tls=".co1-single.qmp-test",
        )
        vm.save()
        monkeypatch.setenv("LTVM_WHPX_STORE", str(store / "different"))
        monkeypatch.setenv("LTVM_WHPX_QMP_BASE", "55000")
        vm = VMInfo.load(vm.name)
        assert vm.overlay_path == store / "overlays" / "co1-single.qcow2"
        assert whpx.qmp_port(vm) == 44123
        assert whpx.qmp_address(vm.socket_path) == whpx_qmp.Address(
            44123, vm.socket_path.parent / vm.backend_state.qmp_tls
        )


def test_snapshots_look_for_the_balloon_the_command_line_names() -> None:
    assert f",id={whpx_snapshot._BALLOON}," in page_reporting.DEVICE


class TestState:
    STATE = State(
        store="/mnt/d/ltvm",
        qmp_port=44123,
        windows_pid=27608,
        qmp_tls=".co1-single.qmp-test",
        shm_client="/mnt/c/q/shmrdmad.exe",
        shm_pipe=r"\\.\pipe\rdma",
    )

    # What every ltvm with this backend reads and writes.
    LINES = (
        "BACKEND=whpx\n"
        "BACKEND_STORE=/mnt/d/ltvm\n"
        "BACKEND_QMP_PORT=44123\n"
        "BACKEND_PID=27608\n"
        "BACKEND_QMP_TLS=.co1-single.qmp-test\n"
        "WHPX_SHM_CLIENT=/mnt/c/q/shmrdmad.exe\n"
        "WHPX_SHM_PIPE=\\\\.\\pipe\\rdma\n"
    )

    def test_a_saved_record(self, store: Path) -> None:
        vm = _vm(**dataclasses.asdict(self.STATE))
        vm.save()
        text = vm.info_path.read_text()
        assert text[text.index("BACKEND=") :] == self.LINES
        assert VMInfo.load(vm.name).backend_state == self.STATE

    def test_a_native_record(self, store: Path) -> None:
        vm = _vm(backend="")
        vm.save()
        text = vm.info_path.read_text()
        assert text[text.index("BACKEND=") :] == (
            "BACKEND=\n"
            "BACKEND_STORE=\n"
            "BACKEND_QMP_PORT=\n"
            "BACKEND_PID=0\n"
            "BACKEND_QMP_TLS=\n"
            "WHPX_SHM_CLIENT=\n"
            "WHPX_SHM_PIPE=\n"
        )
        assert VMInfo.load(vm.name).backend_state == State()

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            (
                f"PID=1\nLAST_BOOT=2\n{LINES}",
                "PID=8\n"
                "LAST_BOOT=9\n"
                "BACKEND=whpx\n"
                "BACKEND_STORE=/mnt/d/ltvm\n"
                "BACKEND_QMP_PORT=44124\n"
                "BACKEND_PID=10\n"
                "BACKEND_QMP_TLS=.co1-single.qmp-test\n"
                "WHPX_SHM_CLIENT=\n"
                "WHPX_SHM_PIPE=\n",
            ),
            (
                "PID=1\nBACKEND=whpx\n",
                "PID=8\n"
                "BACKEND=whpx\n"
                "BACKEND_PID=10\n"
                "LAST_BOOT=9\n"
                "BACKEND_STORE=/mnt/d/ltvm\n"
                "BACKEND_QMP_PORT=44124\n"
                "BACKEND_QMP_TLS=.co1-single.qmp-test\n"
                "WHPX_SHM_CLIENT=\n"
                "WHPX_SHM_PIPE=\n",
            ),
        ],
    )
    def test_a_launch_updates_the_record(
        self, store: Path, before: str, after: str
    ) -> None:
        vm = _vm(**dataclasses.asdict(self.STATE))
        vm.info_path.write_text(before)
        whpx_state.record_launch(vm, 8, 9, windows_pid=10, qmp_port=44124)
        assert vm.info_path.read_text() == after
        saved = VMInfo.load(vm.name)
        assert (saved.pid, saved.last_boot) == (vm.pid, vm.last_boot) == (8, 9)
        assert saved.backend_state == vm.backend_state
        assert whpx.qmp_address(vm.socket_path) == whpx_qmp.Address(
            44124, vm.socket_path.parent / self.STATE.qmp_tls
        )

    @pytest.mark.parametrize(
        ("key", "monitor"), [("BACKEND_PID", True), ("BACKEND_QMP_PORT", False)]
    )
    def test_a_damaged_number(
        self, store: Path, key: str, monitor: bool
    ) -> None:
        vm = _vm()
        vm.info_path.write_text(f"{self.LINES}{key}=x\n")
        with pytest.raises(ValueError):
            VMInfo.load(vm.name)
        if monitor:
            assert whpx.qmp_address(vm.socket_path) is not None
        else:
            with pytest.raises(whpx.WhpxError, match="Old WHPX launch record"):
                whpx.qmp_address(vm.socket_path)

    @pytest.mark.parametrize(
        ("backend", "saved", "changed"),
        [
            ("whpx", "/mnt/d/ltvm", False),
            ("whpx", "/mnt/e/other", True),
            ("whpx", "", False),
            ("", "", False),
        ],
    )
    def test_snapshot_manifests_keep_comparing_the_store(
        self, store: Path, backend: str, saved: str, changed: bool
    ) -> None:
        state = dataclasses.asdict(self.STATE) if backend else {}
        vm = _vm(backend=backend, **state)
        # What an older ltvm wrote, launch fields included.
        old = {
            **mem_snapshot.config_of(vm),
            "backend_store": saved,
            "backend_qmp_port": 1,
            "backend_qmp_tls": "gone",
            "whpx_shm_client": "gone",
            "whpx_shm_pipe": "gone",
        }
        changes = mem_snapshot.config_changes(old, vm)
        assert bool(changes) == changed
        if changed:
            assert changes == [f"backend_store: {saved!r} -> '/mnt/d/ltvm'"]
        assert mem_snapshot.config_changes(mem_snapshot.config_of(vm), vm) == []

    def test_a_native_manifest_without_the_store_compares_equal(
        self, store: Path
    ) -> None:
        vm = _vm(backend="")
        saved = mem_snapshot.config_of(vm)
        assert saved.pop("backend_store") == ""
        assert mem_snapshot.config_changes(saved, vm) == []

    def test_a_store_lost_since_the_snapshot_is_named(
        self, store: Path
    ) -> None:
        saved = mem_snapshot.config_of(_vm(store="/mnt/d/ltvm"))
        assert mem_snapshot.config_changes(saved, _vm(backend="")) == [
            "backend: 'whpx' -> ''",
            "backend_store: '/mnt/d/ltvm' -> ''",
        ]


class TestFeatureGates:
    def test_dumps_from_the_host_over_tcp(self, store: Path) -> None:
        vm = _vm(kdump=False, qmp_tls=".co1-single.qmp-test")
        assert not host_dump.kdump_wanted(vm)
        assert host_dump.kdump_wanted(_vm(kdump=True))
        args = host_dump.qemu_args(vm)
        port = whpx.qmp_port(vm) + 300
        assert (
            f"tcp:127.0.0.1:{port},server=on,wait=off,tls-creds=ltvm-qmp"
            in args
        )
        assert "pvpanic" in args

    def test_pi_drives_use_qcow2_and_normal_nvme_stays_raw(
        self, store: Path
    ) -> None:
        vm = _vm(
            mdt_disks=1, ost_disks=2, ost_pi="mixed", nvme_sizes=[64 << 20]
        )
        for disk in vm.disk_paths()[1:]:
            disk.write_bytes(b"QFI\xfb")
        vm.nvme_paths()[0].touch()
        args = qemu_run.nvme_disk_args(vm)
        assert "format=raw" in args[args.index("-drive") + 1]
        assert sum("format=qcow2" in arg for arg in args) == 2
        assert any("logical_block_size=4096" in arg for arg in args)
        assert any("logical_block_size=512" in arg for arg in args)

    def test_launch_refuses_a_raw_pi_disk(
        self, store: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = _vm(mdt_disks=1, ost_disks=2, ost_pi="mixed")
        first, second = vm.disk_paths()[1:]
        first.write_bytes(b"QFI\xfb")
        second.write_bytes(b"\0" * 512)
        with pytest.raises(SystemExit):
            whpx_launch._check_pi_disks(vm)
        assert f"{second}: WHPX NVMe PI" in capsys.readouterr().err

    def test_dump_is_written_on_windows_and_moved(
        self, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "win_path", lambda p: f"C:/{Path(p).name}")
        vm = _vm()
        staging = whpx.dump_staging(vm)
        seen: list[dict[str, Any]] = []

        class Qmp:
            def execute(self, command: str, arguments: Any = None) -> Any:
                if command == "query-dump-guest-memory-capability":
                    return {"formats": ["elf"]}
                if command == "dump-guest-memory":
                    seen.append(arguments)
                    staging.write_bytes(b"core")
                    staging.chmod(0o444)
                    return {}
                assert command == "query-dump"
                return {"status": "completed"}

        dest = tmp_path / "dump"
        dest.mkdir()
        fmt = host_dump.write_dump(Qmp(), dest, "x86_64", staging)  # type: ignore[arg-type]
        assert fmt == "elf"
        assert seen[0]["protocol"] == "file:C:/co1-single.vmcore"
        core = dest / "vmcore"
        assert core.read_bytes() == b"core"
        assert core.stat().st_mode & 0o200
        assert not staging.exists()

    def test_snapshot_opt_out(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_ACCEL_OPTIONS", "snapshot=off,hyperv=off")

        assert whpx.accel() == "whpx,snapshot=off,hyperv=off"
        assert "snapshots disabled" in mem_snapshot.unsupported(_vm())[0]

    def test_only_a_snapshot_queue_opts_out_of_pmu_automatically(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LTVM_WHPX_ACCEL_OPTIONS", raising=False)
        monkeypatch.delenv(whpx.SNAPSHOT_QUEUE_ENV, raising=False)
        assert whpx.accel() == "whpx,snapshot=auto"
        monkeypatch.setenv(whpx.SNAPSHOT_QUEUE_ENV, "1")
        assert whpx.accel() == "whpx,snapshot=auto,snapshot-disable-pmu=on"
        monkeypatch.setenv(
            "LTVM_WHPX_ACCEL_OPTIONS", "snapshot-disable-pmu=off"
        )
        assert whpx.accel() == "whpx,snapshot-disable-pmu=off,snapshot=auto"

    def test_run_state_over_tcp_without_unix_socket(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm()
        assert not vm.socket_path.exists()
        monkeypatch.setattr(
            vm_commands, "qmp_execute", _returns({"status": "running"})
        )
        assert vm_commands.run_state(vm) == "running"

    def test_snapshot_device_support(self, store: Path) -> None:
        assert mem_snapshot.unsupported(_vm(pin=True, p2pmem="64M")) == []
        assert (
            "ivshmem on shared memory"
            in mem_snapshot.unsupported(_vm(backend="", p2pmem="64M"))[0]
        )
        assert (
            "state in shmrdmad"
            in mem_snapshot.unsupported(_vm(shmrdma="auto"))[0]
        )
        reasons = mem_snapshot.unsupported(
            _vm(p2pmem="64M", nics=[NicSpec.parse("shmnet")])
        )
        assert any("Windows shared section" in reason for reason in reasons)
        assert any("ivshmem on shared memory" in reason for reason in reasons)

    def test_shm_refusal_does_not_ask_the_native_daemon(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def native(vm: VMInfo) -> list[str]:
            pytest.fail("asked as for a native guest")

        monkeypatch.setattr(mem_snapshot, "host_problems", _returns([]))
        monkeypatch.setattr(mem_snapshot, "run_state", _returns("running"))
        monkeypatch.setattr(mem_snapshot, "_shmrdmad_problems", native)
        monkeypatch.setattr(qemu_run, "is_running", _returns(True))
        (why,) = mem_snapshot.refusals([_vm(shmrdma="auto")], single=False)
        assert "Windows shared section" in why

    def test_snapshot_of_nvme_disks_needs_a_new_enough_qemu(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(nvme_sizes=[1 << 30])
        asked = []

        def build(platform: str) -> str:
            asked.append(platform)
            return f"QEMU emulator version {version}"

        monkeypatch.setattr(mem_snapshot, "qemu_build", build)
        version = "11.2.0 (ltvm 6)"
        assert mem_snapshot.unsupported(vm) == []
        version = "11.0.0"
        assert "before 11.1" in mem_snapshot.unsupported(vm)[0]
        assert asked == ["whpx", "whpx"]
        assert "--ost-pi" in mem_snapshot.unsupported(_vm(ost_pi="4k"))[0]

    def test_restore_ignores_old_windows_process_id(self) -> None:
        vm = _vm(windows_pid=101)
        saved = mem_snapshot.config_of(vm)
        assert "backend_pid" not in saved
        saved["backend_pid"] = 99
        assert mem_snapshot.config_changes(saved, vm) == []

    def test_snapshot_checks_the_running_machine_and_balloon(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(page_reporting=False)
        effective = mem_snapshot.effective_of(vm)
        assert effective["machine"] == "q35"
        monkeypatch.setattr(
            mem_snapshot, "qemu_build", _returns("QEMU emulator version 11.2.0")
        )
        monkeypatch.setattr(whpx, "running_accel", _returns(effective["accel"]))
        monkeypatch.setattr(whpx, "running_machine", _returns("pc"))
        responses = {
            "query-version": {"qemu": {"major": 11, "minor": 2, "micro": 0}},
            "qom-get": True,
            "qom-list": [
                {"name": "balloon0", "type": "child<virtio-balloon-pci>"}
            ],
        }
        monkeypatch.setattr(
            mem_snapshot.qmp,
            "default_qmp",
            lambda vm, cmd, *args: responses[cmd],
        )
        problems = mem_snapshot._version_problems([vm], {vm.name: effective})
        assert any("WHPX machine changed" in problem for problem in problems)
        assert any("page_reporting changed" in problem for problem in problems)

        monkeypatch.setattr(whpx, "running_machine", _returns("q35"))
        responses["qom-list"] = []
        assert mem_snapshot._version_problems([vm], {vm.name: effective}) == []

        responses["qom-get"] = False
        responses["whpx-guest-pmu"] = True

        def with_pmu(vm: VMInfo, cmd: str, args: Any = None) -> Any:
            if cmd == "qom-get" and args["property"] == "whpx-guest-pmu":
                return responses["whpx-guest-pmu"]
            return responses[cmd]

        monkeypatch.setattr(mem_snapshot.qmp, "default_qmp", with_pmu)
        (reason,) = mem_snapshot._version_problems([vm], {vm.name: effective})
        assert "cannot save the guest performance monitor" in reason

    def test_timed_out_version_probe_refuses_whpx_snapshot(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm()

        def time_out(cmd: list[str], *, timeout: int, **_kwargs: Any) -> None:
            raise subprocess.TimeoutExpired(cmd, timeout)

        monkeypatch.setattr(mem_snapshot.subprocess, "run", time_out)
        monkeypatch.setattr(host_dump, "booted_with", _returns(False))
        effective = mem_snapshot.effective_of(vm)
        effective["kdump"] = True
        (reason,) = mem_snapshot._version_problems([vm], {vm.name: effective})
        assert "cannot verify the selected Windows QEMU" in reason
        assert "timed out" in reason

    def test_find_snapshots_in_both_default_stores(
        self, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LTVM_SNAPSHOT_DIR", raising=False)
        monkeypatch.setattr(mem_snapshot, "OVERLAYS", tmp_path / "overlays")
        vm = _vm()
        native_scope = mem_snapshot.scope_dir(mem_snapshot.VM, vm.name)
        windows_scope = mem_snapshot.scope_dir(
            mem_snapshot.VM, vm.name, backend=whpx.BACKEND
        )
        assert windows_scope == store / "snapshots" / f"vm-{vm.name}"

        for scope, tag in [(native_scope, "legacy"), (windows_scope, "new")]:
            d = scope / tag
            d.mkdir(parents=True)
            (d / mem_snapshot.MANIFEST).write_text("{}")

        assert mem_snapshot.snapshot_dir(mem_snapshot.VM, vm.name, "new") == (
            windows_scope / "new"
        )
        assert [
            s["tag"]
            for s in mem_snapshot.list_snapshots(mem_snapshot.VM, vm.name)
        ] == ["legacy", "new"]
        mem_snapshot.remove_scope(mem_snapshot.VM, vm.name)
        assert not windows_scope.exists()
        assert not native_scope.exists()

    def test_stage_memory_file(
        self, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm()
        path = tmp_path / "guest.ram"
        stage = whpx_snapshot.stage_save([vm], {vm.name: path}, 0)
        temp = stage.paths[vm.name]
        assert temp.parent.parent == store
        temp.write_bytes(b"memory")
        timings: dict[str, float] = {}
        stage.finish(timings)
        assert "ram_copy_s" in timings
        assert path.read_bytes() == b"memory"
        assert not temp.exists()

        monkeypatch.setattr(whpx_snapshot, "_prepare_launches", _returns({}))
        with whpx_snapshot.prepare_restore([vm], {vm.name: path}, 0) as staged:
            temp = staged.paths[vm.name]
            assert temp.read_bytes() == b"memory"
        assert not temp.exists()
        assert path.read_bytes() == b"memory"

    @pytest.mark.parametrize("saving", [True, False])
    def test_stage_memory_checks_space_before_writing(
        self,
        store: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        saving: bool,
    ) -> None:
        vm = _vm(mem=1024, p2pmem="64M")
        path = tmp_path / "guest.ram"
        path.write_bytes(b"memory")

        def refuse(floor: int, m: disk_reserve.Machine) -> SimpleNamespace:
            assert m.name.startswith("snapshot-ram:")
            assert m.snap == ((1024 + 64) * 1024**2 if saving else 6)
            assert floor == 10 * 1024**3
            assert m.snap_dir is not None and m.snap_dir.parent == store
            return SimpleNamespace(ok=False, reason="full")

        monkeypatch.setattr(disk_reserve, "admit", refuse)
        monkeypatch.setattr(disk_reserve, "forget", lambda name: None)
        monkeypatch.setattr(whpx_snapshot, "_prepare_launches", _returns({}))
        begin: Any = (
            whpx_snapshot.stage_save
            if saving
            else whpx_snapshot.prepare_restore
        )
        with pytest.raises(
            mem_snapshot.SnapshotError, match="WHPX RAM staging"
        ):
            begin([vm], {vm.name: path}, 10 * 1024**3)

        assert not list(store.glob(".snapshot-*"))
        assert path.read_bytes() == b"memory"

    @pytest.mark.parametrize("step", ["abort", "copy"])
    def test_a_staged_save_that_fails_leaves_nothing(
        self,
        store: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        step: str,
    ) -> None:
        vm = _vm()
        ram = {vm.name: tmp_path / "guest.ram"}
        forgotten = []
        monkeypatch.setattr(
            mem_snapshot.disk_reserve, "forget", forgotten.append
        )
        stage = whpx_snapshot.stage_save([vm], ram, 0)
        if step == "abort":
            stage.paths[vm.name].write_bytes(b"memory")
            stage.abort()
        else:
            # QEMU never wrote the staged file, so the copy fails.
            with pytest.raises(
                mem_snapshot.SnapshotError, match="cannot stage WHPX RAM"
            ):
                stage.finish({})
        stage.abort()
        assert not list(store.glob(".snapshot-*"))
        assert len(forgotten) == 1
        assert not ram[vm.name].exists()

    def test_only_whpx_nodes_are_staged(
        self, store: Path, tmp_path: Path
    ) -> None:
        vms = [_vm(), _vm(name="native", backend="")]
        ram = {vm.name: tmp_path / f"{vm.name}.ram" for vm in vms}
        stage = whpx_snapshot.stage_save(vms, ram, 0)
        assert stage.paths["native"] == ram["native"]
        assert stage.paths[vms[0].name] != ram[vms[0].name]
        stage.abort()


class TestLaunch:
    @pytest.mark.parametrize("port", [0, -1, 65236, 65536])
    def test_invalid_saved_port_precedes_credentials(
        self, monkeypatch: pytest.MonkeyPatch, port: int
    ) -> None:
        def create(_socket: Path) -> Path:
            pytest.fail("credentials created for an invalid port")

        monkeypatch.setattr(whpx_qmp, "create_credentials", create)
        monkeypatch.setenv("LTVM_WHPX_QMP_BASE", "65000")
        vm = _vm(qmp_port=port, ip="192.168.100.250")
        with pytest.raises(whpx.WhpxError, match="port out of range"):
            with whpx.qmp_credentials(vm):
                pytest.fail("invalid QMP port")

    def test_launch_requires_credentials(self, store: Path) -> None:
        with (store / "qemu.log").open("w") as log:
            with pytest.raises(whpx.WhpxError, match="fresh QMP credentials"):
                whpx.start(_vm(), ["not-spawned"], log)

    def test_rejects_occupied_watch_port_before_spawn(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(kdump=False, qmp_tls=".co1-single.qmp-test")
        monkeypatch.setattr(
            whpx, "_listening", lambda port, **_kw: port == whpx.watch_port(vm)
        )
        monkeypatch.setattr(whpx.subprocess, "Popen", _returns(None))
        with (store / "qemu.log").open("w") as log:
            with pytest.raises(whpx.WhpxError, match="44350 is already in use"):
                whpx.start(vm, ["not-spawned"], log)

    @pytest.mark.parametrize("write_fails", [False, True])
    def test_authenticates_main_and_watch_before_saving(
        self, store: Path, monkeypatch: pytest.MonkeyPatch, write_fails: bool
    ) -> None:
        vm = _vm(
            qmp_port=44050,
            qmp_tls=".co1-single.qmp-test",
            kdump=False,
        )
        vm.save()
        operations: list[object] = []

        class Process:
            pid = 442
            poll = _returns(None)

            def kill(self) -> None:
                operations.append("kill")

            def wait(self) -> None:
                operations.append("wait")

        class Monitor:
            def __init__(self, addr: whpx_qmp.Address, timeout: float) -> None:
                assert addr.credentials is not None
                assert addr.credentials.name == vm.backend_state.qmp_tls
                operations.append(addr.port)

            def close(self) -> None:
                operations.append("close")

        monkeypatch.setattr(whpx, "_listening", _returns(False))
        pidfiles: list[Path] = []

        def popen(argv: list[str], **_kwargs: Any) -> Process:
            path = Path(argv[argv.index("-pidfile") + 1])
            path.write_text("27608\n")
            pidfiles.append(path)
            return Process()

        monkeypatch.setattr(whpx, "win_path", str)
        monkeypatch.setattr(whpx.subprocess, "Popen", popen)
        monkeypatch.setattr(host_dump, "Qmp", Monitor)
        if write_fails:

            def reject(_vm: VMInfo, fields: dict[str, Any]) -> None:
                assert fields["PID"] == 442
                raise OSError("disk full")

            monkeypatch.setattr(VMInfo, "_update_fields", reject)
        with (store / "qemu.log").open("w") as log:
            if write_fails:
                with pytest.raises(OSError, match="disk full"):
                    whpx.start(vm, ["fake-qemu"], log)
            else:
                assert whpx.start(
                    vm, ["fake-qemu"], log, shm_control=("daemon.exe", "pipe")
                ) == (442, 27608)
        assert len(pidfiles) == 1 and not pidfiles[0].exists()
        assert operations[:4] == [44050, "close", 44350, "close"]
        saved = VMInfo.load(vm.name)
        if write_fails:
            assert operations[4:] == ["kill", "wait"]
            assert saved.pid == vm.pid == 0
            assert saved.backend_state.windows_pid == 0
            assert not saved.backend_state.store
        else:
            assert operations[4:] == []
            assert saved.pid == vm.pid == 442
            assert saved.backend_state.windows_pid == 27608
            assert saved.last_boot > 0
            assert saved.backend_state.store == str(store)
            assert saved.backend_state.qmp_port == 44050
            assert saved.backend_state.shm_client == "daemon.exe"
            assert saved.backend_state.shm_pipe == "pipe"

    def test_authentication_failure_kills_and_reaps_qemu(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = _vm(qmp_tls=".co1-single.qmp-test", kdump=True)
        operations: list[str] = []

        class Process:
            poll = _returns(None)

            def kill(self) -> None:
                operations.append("kill")

            def wait(self) -> None:
                operations.append("wait")

        def reject(*_a: object, **_kw: object) -> None:
            raise OSError("authentication failed")

        clock = iter((0.0, 0.0, 31.0))
        monkeypatch.setattr(whpx.time, "monotonic", lambda: next(clock))
        monkeypatch.setattr(whpx.time, "sleep", _returns())
        monkeypatch.setattr(whpx, "_listening", _returns(False))
        monkeypatch.setattr(whpx, "win_path", str)
        monkeypatch.setattr(whpx.subprocess, "Popen", _returns(Process()))
        monkeypatch.setattr(host_dump, "Qmp", reject)
        with (store / "qemu.log").open("w") as log:
            with pytest.raises(whpx.WhpxError, match="did not authenticate"):
                whpx.start(vm, ["fake-qemu"], log)
        assert operations == ["kill", "wait"]

    @pytest.fixture
    def launched(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        request: pytest.FixtureRequest,
    ) -> tuple[VMInfo, list[str]]:
        seen: list[str] = []
        mode = getattr(request, "param", False)
        incoming = mode is True
        file_ram = mode == "file"
        monkeypatch.delenv("LTVM_WHPX_ACCEL_OPTIONS", raising=False)

        def start(
            vm: VMInfo,
            argv: list[str],
            log: Any,
            *,
            shm_control: tuple[str, str],
        ) -> tuple[int, int]:
            seen.extend(argv)
            whpx_state.record_launch(
                vm,
                4242,
                1,
                windows_pid=27608,
                qmp_port=whpx.qmp_port(vm),
                shm_client=shm_control[0],
                shm_pipe=shm_control[1],
            )
            return 4242, 27608

        @contextmanager
        def credentials(vm: VMInfo) -> Iterator[str]:
            vm.backend_state = dataclasses.replace(
                vm.backend_state, qmp_tls=f".{vm.name}.qmp-test"
            )
            yield "tls-creds-x509,id=ltvm-qmp,endpoint=server,verify-peer=on,dir=fake"

        monkeypatch.setattr(whpx, "host_problem", _returns(None))
        monkeypatch.setattr(whpx, "ensure_qemu", _returns(None))
        monkeypatch.setattr(
            whpx, "ensure_network", _returns("C:/store/guest/s")
        )
        monkeypatch.setattr(qemu_run, "_shmrdma_preflight", _returns(None))
        monkeypatch.setattr(
            whpx, "cached_kernel", _returns(Path("/mnt/c/s/kernels/vmlinuz-1"))
        )
        monkeypatch.setattr(whpx, "store", _returns(Path("/mnt/c/s")))
        monkeypatch.setattr(whpx, "start", start)
        monkeypatch.setattr(whpx, "qmp_credentials", credentials)
        monkeypatch.setattr(whpx, "pin_vm", _returns(None))
        monkeypatch.setattr(
            whpx_placement, "plan_for", _returns(object() if incoming else None)
        )
        monkeypatch.setattr(whpx_placement, "apply", _returns(True))
        if incoming:

            def premature_cont(*args: Any) -> None:
                pytest.fail(
                    f"QMP command during pinned incoming startup: {args}"
                )

            monkeypatch.setattr(vm_commands, "qmp_execute", premature_cont)
        monkeypatch.setattr(Path, "exists", _returns(True))
        vm = _vm(
            mdt_disks=1,
            nics=[NicSpec(type="tcp")],
            nic_ips=["10.0.0.5"],
            p2pmem="64M",
            kernel="/k/vmlinuz",
        )
        vm.save()
        monkeypatch.setattr(whpx, "prepare_memory_check", _returns())
        if file_ram:
            monkeypatch.setattr(
                whpx, "file_ram_dir", _returns(Path("/mnt/c/ram,files"))
            )
        plan = whpx_launch.prepare(vm)
        whpx_launch._start(vm, plan, "C:/store/guest/s", incoming=incoming)
        return vm, seen

    def test_argv(self, launched: tuple[VMInfo, list[str]]) -> None:
        vm, argv = launched
        assert argv[0] == "/mnt/c/qemu/qemu-system-x86_64.exe"
        assert argv[argv.index("-machine") + 1] == "q35"
        assert argv[argv.index("-accel") + 1] == "whpx,snapshot=auto"
        assert "-incoming" not in argv
        assert argv[argv.index("-kernel") + 1] == "C:/s/kernels/vmlinuz-1"
        assert argv[argv.index("-qmp") + 1] == (
            "tcp:127.0.0.1:44050,server=on,wait=off,tls-creds=ltvm-qmp"
        )
        assert "-daemonize" not in argv
        assert "-pidfile" not in argv
        assert "rng-builtin,id=rng0" in argv
        drives = [a for a in argv if a.startswith("id=")]
        assert drives[0].startswith(
            "id=rootfs,file=C:/s/overlays/co1-single.qcow2,format=qcow2"
        )
        assert "file=C:/s/overlays/co1-single-disk1.img" in drives[1]
        assert "discard=unmap,detect-zeroes=unmap" in drives[1]

    @pytest.mark.parametrize("launched", ["sparse-zeroes"], indirect=True)
    def test_windows_sparse_disk_keeps_drive_discard_policy(
        self, launched: tuple[VMInfo, list[str]]
    ) -> None:
        _, argv = launched
        disk = next(arg for arg in argv if arg.startswith("id=disk1,"))
        assert "discard=unmap,detect-zeroes=unmap" in disk

    @pytest.mark.parametrize("launched", ["file"], indirect=True)
    def test_disk_backed_ram_argv(
        self, launched: tuple[VMInfo, list[str]]
    ) -> None:
        vm, argv = launched
        assert argv[argv.index("-machine") + 1] == "q35,memory-backend=pc.ram"
        assert mem_snapshot.effective_of(vm)["machine"] == (
            "q35,memory-backend=pc.ram"
        )
        assert (
            f"memory-backend-win32-shared,id=pc.ram,size={vm.mem}M,"
            "backing-dir=C:/ram,,files"
        ) in argv
        assert any(
            opt.startswith("memory-backend-ram,id=p2pmem") for opt in argv
        )

    @pytest.mark.parametrize("launched", [True], indirect=True)
    def test_incoming_argv(self, launched: tuple[VMInfo, list[str]]) -> None:
        _, argv = launched
        assert argv[argv.index("-accel") + 1] == "whpx,snapshot=auto"
        assert "-S" in argv
        assert argv[argv.index("-incoming") + 1] == "defer"

    def test_every_nic_is_a_switch_port(
        self, launched: tuple[VMInfo, list[str]]
    ) -> None:
        _vm_, argv = launched
        netdevs = [a for a in argv if a.startswith("stream,")]
        assert len(netdevs) == 2
        assert all(
            "addr.type=unix,addr.path=C:/store/guest/s,reconnect-ms=500" in n
            for n in netdevs
        )
        nics = [a for a in argv if a.startswith("virtio-net-pci")]
        assert all(f"host_mtu={whpx.GUEST_MTU}" in n for n in nics)
        assert not any(a.startswith("tap,") for a in argv)

    def test_records_the_pid(self, launched: tuple[VMInfo, list[str]]) -> None:
        vm, _argv = launched
        saved = VMInfo.load(vm.name)
        assert saved.pid == 4242
        assert saved.backend_state.windows_pid == 27608

    def test_p2pmem_is_a_private_pci_bar(
        self, launched: tuple[VMInfo, list[str]]
    ) -> None:
        _vm_, argv = launched
        assert "memory-backend-ram,id=p2pmem0,size=64M" in argv
        assert "ivshmem-plain,id=p2pmemdev0,memdev=p2pmem0,master=on" in argv

    def test_shared_preparation_does_not_take_launch_lock(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import image_store, kernel_store

        vm = _vm()
        vm.overlay_path.touch()
        held = False
        steps = []

        @contextmanager
        def launch_lock() -> Iterator[None]:
            nonlocal held
            held = True
            try:
                yield
            finally:
                held = False

        def step(label: str, expected: bool) -> Callable[..., Any]:
            def run(*_args: Any, **_kw: Any) -> None:
                assert held is expected, label
                steps.append(label)

            return run

        def prepare(*_args: Any, **_kwargs: Any) -> whpx_launch.Launch:
            step("prepare", False)()
            return whpx_launch.Launch("whpx", "", "", [], "", {})

        monkeypatch.setattr(qemu_run, "is_running", _returns(False))
        monkeypatch.setattr(image_store, "check_backing", _returns(None))
        monkeypatch.setattr(kernel_store, "check_kernel", _returns(None))
        monkeypatch.setattr(launch_hold, "_launch_lock", launch_lock)
        monkeypatch.setattr(whpx_launch, "prepare", prepare)
        monkeypatch.setattr(whpx, "ensure_network", step("network", False))
        monkeypatch.setattr(whpx, "memory_shortfall", step("admit", True))
        monkeypatch.setattr(whpx_launch, "_start", step("spawn", True))
        vm_launch.launch_qemu(vm)
        assert steps == ["prepare", "network", "admit", "spawn"]

    def test_only_native_vms_of_a_group_use_the_native_path(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import image_store, kernel_store

        ours = [_vm(name=f"co1-w{i}", fork_mb=512) for i in range(2)]
        native = [_vm(name=f"co1-n{i}", backend="") for i in range(2)]
        plan = whpx_launch.Launch("whpx", "", "", [], "", {})
        windows: list[Any] = []
        admitted: list[str] = []
        preflight: list[str] = []
        started: list[str] = []

        def admit(*vms: VMInfo, **_kw: object) -> None:
            admitted.extend(vm.name for vm in vms)

        monkeypatch.setattr(Path, "exists", _returns(True))
        monkeypatch.setattr(qemu_run, "is_running", _returns(False))
        monkeypatch.setattr(vm_launch, "is_macos", _returns(False))
        monkeypatch.setattr(admission, "_running_vms", _returns([]))
        monkeypatch.setattr(image_store, "check_backing", _returns(None))
        monkeypatch.setattr(kernel_store, "check_kernel", _returns(None))
        monkeypatch.setattr(launch_hold, "_launch_lock", nullcontext)
        monkeypatch.setattr(launch_hold, "_older_kept_out", nullcontext)
        monkeypatch.setattr(launch_hold, "hold", nullcontext)
        monkeypatch.setattr(vm_launch, "_refuse_started", _returns(None))
        monkeypatch.setattr(vm_launch, "_claim", _returns(None))
        monkeypatch.setattr(admission, "_memory_shortfall", admit)
        monkeypatch.setattr(admission, "_cpu_shortfall", _returns(None))
        monkeypatch.setattr(admission, "_share_shortfall", _returns(None))
        monkeypatch.setattr(
            qemu_run, "_shmrdma_preflight", lambda vm: preflight.append(vm.name)
        )
        monkeypatch.setattr(
            qemu_run, "_start_qemu", lambda vm, **_kw: started.append(vm.name)
        )
        monkeypatch.setattr(
            whpx_launch,
            "launch",
            lambda vm, **kw: windows.append((vm.name, kw)),
        )
        vm_launch.launch_together(
            [ours[0], native[0], ours[1], native[1]],
            wait_seconds=7,
            incoming=False,
            plans={"co1-w1": plan},
        )
        common = {"wait_seconds": 7, "incoming": False}
        assert windows == [
            ("co1-w0", {**common, "plan": None}),
            ("co1-w1", {**common, "plan": plan}),
        ]
        assert admitted == preflight == started == ["co1-n0", "co1-n1"]
        assert [vm.fork_mb for vm in ours] == [512, 512]

        windows.clear()
        admitted.clear()
        vm_launch.launch_qemu(ours[1], incoming=True, plans={"co1-w1": plan})
        assert windows == [
            ("co1-w1", {"wait_seconds": 0, "incoming": True, "plan": plan})
        ]
        assert admitted == []


@pytest.mark.skipif(shutil.which("openssl") is None, reason="requires OpenSSL")
def test_qmp_tls_authenticates_both_peers_and_requires_saved_files(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(whpx_qmp, "wsl_unc_path", _returns("wsl"))
    openssl_config = store / "host-openssl.cnf"
    openssl_config.write_text(
        "[req]\n"
        "distinguished_name=dn\n"
        "x509_extensions=host_ca\n"
        "[dn]\n"
        "[host_ca]\n"
        "basicConstraints=critical,CA:TRUE\n"
        "nameConstraints=critical,permitted;DNS:example.invalid\n"
    )
    monkeypatch.setenv("OPENSSL_CONF", str(openssl_config))
    vm = _vm()
    credentials = whpx_qmp.create_credentials(vm.socket_path)
    wrong_ca = whpx_qmp.create_credentials(vm.socket_path)
    assert credentials.stat().st_mode & 0o777 == 0o750
    assert sorted(file.name for file in credentials.iterdir()) == [
        "ca-cert.pem",
        "server-cert.pem",
        "server-key.pem",
    ]
    assert all(
        file.stat().st_mode & 0o777 == 0o640 for file in credentials.iterdir()
    )

    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.verify_mode = ssl.CERT_REQUIRED
    ca = credentials / "ca-cert.pem"
    server_tls.load_verify_locations(str(ca))
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    server_tls.load_cert_chain(
        str(credentials / "server-cert.pem"),
        str(credentials / "server-key.pem"),
    )
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(3)
        port = server.getsockname()[1]
        accepts: list[bool] = []

        def serve() -> None:
            for _ in range(3):
                conn, _addr = server.accept()
                with conn:
                    conn.settimeout(2)
                    try:
                        with server_tls.wrap_socket(
                            conn, server_side=True
                        ) as peer:
                            accepts.append(bool(peer.getpeercert()))
                            peer.sendall(b"authenticated")
                    except ssl.SSLError:
                        accepts.append(False)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        address = whpx_qmp.Address(port, credentials)
        with address.connect(2) as peer:
            assert peer.recv(32) == b"authenticated"
        with pytest.raises(ssl.SSLCertVerificationError):
            whpx_qmp.Address(port, wrong_ca).connect(2)
        anonymous = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        anonymous.load_verify_locations(str(ca))
        with pytest.raises(ssl.SSLError) as rejected:
            with socket.create_connection(
                ("127.0.0.1", port), timeout=2
            ) as conn:
                with anonymous.wrap_socket(
                    conn, server_hostname="localhost"
                ) as peer:
                    peer.recv(32)
        assert not isinstance(rejected.value, ssl.SSLCertVerificationError)
        thread.join(timeout=4)
        assert accepts == [True, False, False]

    (credentials / "server-key.pem").unlink()
    with pytest.raises(FileNotFoundError):
        address.connect(2)


class TestMemoryBudget:
    def test_whpx_guests_are_not_this_hosts_memory(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        native = _vm(name="co1-a", backend="")
        monkeypatch.setattr(
            admission, "_running_vms", _returns([native, _vm(name="co1-b")])
        )
        assert admission._memory_vms() == [native]

    def test_list_does_not_show_the_stubs_memory(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(vm_commands, "_rss_mb", _returns(2))
        assert vm_commands._vm_rss_mb(_vm(pid=5)) is None
        assert vm_commands._vm_rss_mb(_vm(pid=5, backend="")) == 2


class TestDestroy:
    def test_removes_the_disks_in_the_store(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(vm_commands, "OVERLAYS", store.parent / "overlays")
        monkeypatch.setattr(vm_commands, "SOCKETS", store.parent / "sockets")
        vm = _vm(mdt_disks=1)
        vm.save()
        mine = [vm.overlay_path, vm.disk_path(1)]
        other = store / "overlays" / "co1-single2.qcow2"
        for f in [*mine, other]:
            f.write_text("")
        vm_commands._destroy_vm_artifacts(vm.name)
        assert not any(f.exists() for f in mine)
        assert other.exists()
        assert not vm.info_path.exists()

    def test_partner_removes_a_gone_primarys_disks(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(vm_commands, "OVERLAYS", store.parent / "overlays")
        monkeypatch.setattr(vm_commands, "SOCKETS", store.parent / "sockets")
        left = store / "overlays" / "co1-mds-disk1.img"
        left.write_text("")
        partner = _vm(name="co1-mds2", disks_from="co1-mds")
        partner.save()
        primary = _vm(name="co1-mds", ip="192.168.100.51", mdt_disks=1)
        primary.save()
        vm_commands._destroy_vm_artifacts(partner.name)
        assert left.exists()
        partner.save()
        primary.info_path.unlink()
        vm_commands._destroy_vm_artifacts(partner.name)
        assert not left.exists()


class TestDoctor:
    def test_names_relay_tls_and_selected_bundle_problems(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _vm(p2pmem="64M", qmp_tls=".co1-single.qmp-missing")
        local = store / "local-qemu"
        _bundle(store).rename(local)
        executable = local / "qemu-system-x86_64.exe"
        monkeypatch.setenv("LTVM_WHPX_QEMU", str(local))
        monkeypatch.setattr(whpx, "host_problem", _returns(None))
        monkeypatch.setattr(qemu_run, "is_running", _returns(True))
        commands = []

        def run(
            cmd: list[str], **kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            commands.append(cmd)
            if cmd[0] == str(executable):
                return subprocess.CompletedProcess(
                    cmd, 1, "", "TLS credentials support requires GNUTLS"
                )
            assert "-lcrypto" in cmd
            assert "openssl/crypto.h" in kwargs["input"]
            return subprocess.CompletedProcess(
                cmd, 1, "", "cannot find -lcrypto"
            )

        monkeypatch.setattr(whpx.shutil, "which", _returns("/usr/bin/cc"))
        monkeypatch.setattr(whpx.subprocess, "run", run)
        issues, _, _ = settled(whpx_report.doctor([vm]))
        assert len(issues) == 3
        out = "\n".join(issues)
        assert "OpenSSL development headers and libcrypto" in out
        assert "needs GnuTLS" in out
        assert "missing or unreadable QMP credentials" in out
        assert "server-key.pem" in out
        assert len(commands) == 2

    def test_names_a_disk_with_no_vm(
        self, store: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = _vm()
        for name in ("co1-single.qcow2", "co1-single-disk1.img"):
            (store / "overlays" / name).write_text("")
        (store / "overlays" / "co9-gone-disk2.img").write_text("")
        (orphan,), _, _ = settled(whpx_report._orphans({vm.name}), level=ADVICE)
        assert "co9-gone-disk2.img (no VM 'co9-gone'" in orphan


@pytest.mark.skipif(shutil.which("openssl") is None, reason="requires OpenSSL")
def test_qmp_clients_over_tls(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(whpx_qmp, "wsl_unc_path", _returns("wsl"))
    vm = _vm()
    credentials = whpx_qmp.create_credentials(vm.socket_path)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.verify_mode = ssl.CERT_REQUIRED
    server_tls.load_verify_locations(str(credentials / "ca-cert.pem"))
    server_tls.load_cert_chain(
        str(credentials / "server-cert.pem"),
        str(credentials / "server-key.pem"),
    )
    ok = b'{"return": {}}\n'
    release = threading.Event()

    def serve(server: socket.socket, replies: list[bytes]) -> None:
        conn, _addr = server.accept()
        with server_tls.wrap_socket(conn, server_side=True) as peer:
            peer.settimeout(5)
            peer.sendall(b'{"QMP": {}}\n')
            for reply in replies:
                peer.recv(4096)
                peer.sendall(reply)
            if len(replies) > 2:
                release.wait(5)
                peer.sendall(b'nt": "RESUME"}\n')
                peer.recv(4096)

    def listen(replies: list[bytes]) -> tuple[int, threading.Thread]:
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(5)
        thread = threading.Thread(
            target=serve, args=(server, replies), daemon=True
        )
        thread.start()
        return server.getsockname()[1], thread

    def record(port: int) -> None:
        vm.backend_state = dataclasses.replace(
            vm.backend_state, qmp_port=port, qmp_tls=credentials.name
        )
        vm.save()

    port, thread = listen([ok, b'{"return": {"status": "running"}}\n'])
    record(port)
    assert qmp.qmp_execute(vm.socket_path, "query-status") == {
        "status": "running"
    }
    thread.join(5)

    padding = b'{"event": "PAD", "data": "' + b"x" * 40000 + b'"}\n'
    port, thread = listen([ok, ok + padding * 3, b'{"event": "STOP"}\n{"eve'])
    record(port - whpx._WATCH_OFFSET)
    monitor = host_dump._connect(host_dump.watch_socket(vm.name), wait=1)
    assert monitor is not None
    with contextlib.closing(monitor):
        assert monitor.wait_events(0) == []
        assert monitor.wait_events(0.05) == []
        assert monitor.execute("stop") == {}
        got: list[str] = []
        deadline = time.monotonic() + 5
        while len(got) < 3 and time.monotonic() < deadline:
            got += [e["event"] for e in monitor.wait_events(1)]
        assert got == ["PAD"] * 3
        with pytest.raises(TimeoutError, match="did not answer"):
            monitor.execute("cont", timeout=0.2)
        assert [e["event"] for e in monitor.wait_events(0)] == ["STOP"]
        release.set()
        assert [e["event"] for e in monitor.wait_events(5)] == ["RESUME"]
    thread.join(5)
