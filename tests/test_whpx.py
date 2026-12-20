"""Tests for the whpx backend: Windows QEMU started from WSL2."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    guest_reclaim,
    host_dump,
    mem_snapshot,
    page_reporting,
    qemu_run,
    vm_commands,
    whpx,
)
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo


def _returns(value: object = None) -> Callable[..., object]:
    def stub(*_a: object, **_k: object) -> object:
        return value

    return stub


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """VM_DIR and a whpx store under tmp_path, with a host that passes."""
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
    return root


def _vm(**kw: Any) -> VMInfo:
    fields: dict[str, Any] = {
        "name": "co1-single",
        "ip": "192.168.100.50",
        "mac": "AA:FC:00:01:02:03",
        "arch": "x86_64",
        "backend": "whpx",
    }
    fields.update(kw)
    return VMInfo(**fields)


class TestPaths:
    def test_win_path(self) -> None:
        assert whpx.win_path("/mnt/c/ltvm/a b/x.qcow2") == "C:/ltvm/a b/x.qcow2"
        assert whpx.win_path(Path("/mnt/d")) == "D:/"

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
    def test_picks_the_highest_class(self) -> None:
        listing = "0:1\n1:1\n2:0\n3:0\n"
        assert whpx.parse_fast_cores(listing) == 0b0011

    def test_one_class_means_no_pinning(self) -> None:
        assert whpx.parse_fast_cores("0:0\n1:0\n2:0\n") == 0

    def test_ignores_what_it_cannot_read(self) -> None:
        assert whpx.parse_fast_cores("junk\n0:1\n1:0\n70:1\n") == 0b01

    def test_pin_off(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_PIN", "off")
        monkeypatch.setattr(whpx, "powershell", _returns("0:1\n1:0\n"))
        assert whpx.fast_core_mask() == 0

    def test_mask_is_cached(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "powershell", _returns("0:1\n1:1\n2:0\n"))
        assert whpx.fast_core_mask() == 3
        monkeypatch.setattr(whpx, "powershell", _returns("0:0\n"))
        assert whpx.fast_core_mask() == 3


class TestQmpEndpoint:
    def test_whpx_vm(self, store: Path) -> None:
        vm = _vm()
        vm.info_path.write_text("IP=192.168.100.50\nBACKEND=whpx\n")
        assert whpx.qmp_endpoint(vm.socket_path) == ("127.0.0.1", 44050)
        assert whpx.qmp_port(vm) == 44050

    def test_native_vm_keeps_its_socket(self, store: Path) -> None:
        vm = _vm(backend="")
        vm.info_path.write_text("IP=192.168.100.50\nBACKEND=\n")
        assert whpx.qmp_endpoint(vm.socket_path) is None

    def test_no_info(self, store: Path) -> None:
        assert whpx.qmp_endpoint(_vm().socket_path) is None
        assert whpx.qmp_endpoint(Path("/nowhere/x.watch.sock")) is None

    def test_base_from_the_environment(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_WHPX_QMP_BASE", "50000")
        vm = _vm()
        vm.info_path.write_text("IP=192.168.100.7\nBACKEND=whpx\n")
        assert whpx.qmp_endpoint(vm.socket_path) == ("127.0.0.1", 50007)


class TestVmProblem:
    def test_plain_vm_is_fine(self, store: Path) -> None:
        assert whpx.vm_problem(_vm(mdt_disks=1, ost_disks=2)) is None

    @pytest.mark.parametrize(
        ("fields", "why"),
        [
            ({"arch": "aarch64"}, "x86_64 guests only"),
            ({"shmrdma": "x"}, "no shmrdma"),
            ({"host_node": 0}, "NUMA node"),
            ({"disk_dir": "/home/me/disks"}, "not on a Windows drive"),
            ({"disk_prealloc": "falloc"}, "preallocate"),
            ({"share_disks": True}, "shared data disks"),
            ({"nics": [NicSpec(type="o2ib")]}, "no o2ib NICs"),
        ],
    )
    def test_refusals(
        self, store: Path, fields: dict[str, Any], why: str
    ) -> None:
        problem = whpx.vm_problem(_vm(**fields))
        assert problem and why in problem

    def test_disk_dir_on_a_windows_drive(self, store: Path) -> None:
        assert whpx.vm_problem(_vm(disk_dir="/mnt/d/disks")) is None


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

    def test_names_a_missing_qemu(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "is_wsl2", _returns(True))
        monkeypatch.setenv("LTVM_WHPX_STORE", "/mnt/c/ltvm")
        monkeypatch.setenv("LTVM_WHPX_QEMU", "/mnt/c/no-such-qemu")
        problem = whpx.host_problem()
        assert problem and "no Windows QEMU at /mnt/c/no-such-qemu" in problem


class TestBackendChoice:
    def test_default_is_native(self, store: Path) -> None:
        assert vm_commands._backend_for(argparse.Namespace()) == ""

    def test_flag(self, store: Path) -> None:
        args = argparse.Namespace(backend="whpx")
        assert vm_commands._backend_for(args) == "whpx"

    def test_site_default_and_its_override(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LTVM_BACKEND", "whpx")
        assert vm_commands._backend_for(argparse.Namespace()) == "whpx"
        native = argparse.Namespace(backend="native")
        assert vm_commands._backend_for(native) == ""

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


class TestFeatureGates:
    def test_no_page_reporting_or_reclaim(self, store: Path) -> None:
        assert not page_reporting.wanted(_vm(page_reporting=True))
        assert not guest_reclaim.wanted(_vm(guest_reclaim=True))

    def test_guest_dumps_itself(self, store: Path) -> None:
        assert host_dump.kdump_wanted(_vm(kdump=False))

    def test_no_memory_snapshot(self, store: Path) -> None:
        assert any("whpx" in why for why in mem_snapshot.unsupported(_vm()))


class TestLaunch:
    @pytest.fixture
    def launched(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[VMInfo, list[str]]:
        seen: list[str] = []

        def start(vm: Any, argv: list[str], log: Any) -> int:
            seen.extend(argv)
            return 4242

        monkeypatch.setattr(whpx, "host_problem", _returns(None))
        monkeypatch.setattr(whpx, "ensure_network", _returns(None))
        monkeypatch.setattr(
            whpx, "cached_kernel", _returns(Path("/mnt/c/s/kernels/vmlinuz-1"))
        )
        monkeypatch.setattr(whpx, "store", _returns(Path("/mnt/c/s")))
        monkeypatch.setattr(whpx, "start", start)
        monkeypatch.setattr(whpx, "pin_vm", _returns(None))
        monkeypatch.setattr(Path, "exists", _returns(True))
        vm = _vm(mdt_disks=1, nics=[NicSpec(type="tcp")], nic_ips=["10.0.0.5"])
        vm.save()
        qemu_run._start_qemu_whpx(vm, "console=ttyS0", Path("/k/vmlinuz"))
        return vm, seen

    def test_argv(self, launched: tuple[VMInfo, list[str]]) -> None:
        vm, argv = launched
        assert argv[0] == "/mnt/c/qemu/qemu-system-x86_64.exe"
        assert argv[argv.index("-machine") + 1] == "q35,accel=whpx"
        assert argv[argv.index("-kernel") + 1] == "C:/s/kernels/vmlinuz-1"
        assert argv[argv.index("-qmp") + 1] == (
            "tcp:127.0.0.1:44050,server=on,wait=off"
        )
        assert "-daemonize" not in argv
        assert "-pidfile" not in argv
        assert "rng-builtin,id=rng0" in argv
        drives = [a for a in argv if a.startswith("id=")]
        assert drives[0].startswith(
            "id=rootfs,file=C:/s/overlays/co1-single.qcow2,format=qcow2"
        )
        assert "file=C:/s/overlays/co1-single-disk1.img" in drives[1]

    def test_every_nic_is_a_switch_port(
        self, launched: tuple[VMInfo, list[str]]
    ) -> None:
        _vm_, argv = launched
        netdevs = [a for a in argv if a.startswith("stream,")]
        assert len(netdevs) == 2
        assert all("addr.port=44900,reconnect-ms=500" in n for n in netdevs)
        nics = [a for a in argv if a.startswith("virtio-net-pci")]
        assert all(f"host_mtu={whpx.GUEST_MTU}" in n for n in nics)
        assert not any(a.startswith("tap,") for a in argv)

    def test_records_the_pid(self, launched: tuple[VMInfo, list[str]]) -> None:
        vm, _argv = launched
        assert VMInfo.load(vm.name).pid == 4242


class TestMemoryBudget:
    def test_whpx_guests_are_not_this_hosts_memory(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        native = _vm(name="co1-a", backend="")
        monkeypatch.setattr(
            qemu_run, "_running_vms", _returns([native, _vm(name="co1-b")])
        )
        assert qemu_run._memory_vms() == [native]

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
