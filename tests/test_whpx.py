"""Tests for the whpx backend: Windows QEMU started from WSL2."""

from __future__ import annotations

import argparse
import os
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


def _bundle(store: Path, features: str = "ram-discard nmi") -> Path:
    """A stand-in for ltvm's unpacked QEMU for Windows."""
    bundle = store / f"qemu-{whpx.QEMU_VERSION}"
    bundle.mkdir()
    (bundle / "qemu-system-x86_64.exe").write_text("")
    (bundle / "LTVM-QEMU").write_text(f"version=1\nfeatures={features}\n")
    return bundle


class TestQemuChoice:
    @pytest.fixture(autouse=True)
    def _no_site_qemu(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LTVM_WHPX_QEMU")

    def test_the_bundle_once_fetched(self, store: Path) -> None:
        assert whpx.qemu_dir() == Path(whpx.DEFAULT_QEMU)
        assert whpx.qemu_features() == frozenset()
        bundle = _bundle(store)
        assert whpx.qemu_dir() == bundle
        assert whpx.qemu_features() == {"ram-discard", "nmi"}

    def test_the_sites_qemu_wins(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _bundle(store)
        monkeypatch.setenv("LTVM_WHPX_QEMU", "/mnt/d/qemu")
        assert whpx.qemu_dir() == Path("/mnt/d/qemu")
        assert whpx.qemu_features() == frozenset()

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
        monkeypatch.setattr(whpx, "DEFAULT_QEMU", str(store / "none"))
        with pytest.raises(whpx.WhpxError, match="checksum mismatch"):
            whpx.ensure_qemu()
        assert not whpx.bundled_qemu_dir().exists()
        assert not list(store.glob(".qemu*"))

    def test_page_reporting_follows_the_qemu(self, store: Path) -> None:
        assert not page_reporting.wanted(_vm(page_reporting=True))
        _bundle(store)
        assert page_reporting.wanted(_vm())
        assert not guest_reclaim.wanted(_vm(guest_reclaim=True))


class TestWindowsMemory:
    def test_refuses_past_the_commit_limit(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "commit_mb", _returns((4000, 50000)))
        problem = whpx.memory_problem(_vm(mem=2048))
        assert problem and "4000 MiB of commit free of 50000" in problem
        assert whpx.memory_problem(_vm(mem=1024)) is None

    def test_unknown_or_off_admits(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "commit_mb", _returns(None))
        assert whpx.memory_problem(_vm(mem=2048)) is None
        monkeypatch.setattr(whpx, "commit_mb", _returns((10, 50000)))
        monkeypatch.setenv("LTVM_WHPX_COMMIT_CHECK", "off")
        assert whpx.memory_problem(_vm(mem=2048)) is None

    def test_commit_from_windows_host_tool(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(whpx, "_host_tool", _returns("2048000 4096000\n"))
        assert whpx.commit_mb() == (2000, 4000)

    def test_commit_from_powershell(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unavailable(*args: str, **kwargs: Any) -> str:
            raise whpx.WhpxError("host tool unavailable")

        monkeypatch.setattr(whpx, "_host_tool", unavailable)
        monkeypatch.setattr(whpx, "powershell", _returns("2048000 4096000\n"))
        assert whpx.commit_mb() == (2000, 4000)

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
        assert whpx.working_set_mb(_vm(backend_pid=27608)) == 1673
        assert whpx.working_set_mb(_vm(backend_pid=5828)) == 500
        assert whpx.working_set_mb(_vm(backend_pid=1)) is None
        assert whpx.working_set_mb(_vm()) is None
        whpx._working_sets.cache_clear()


class TestPruneStore:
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
        removed = whpx.prune_store(now + 10)
        assert removed == [old_qemu]
        removed = whpx.prune_store(now + 2 * whpx._PRUNE_GRACE_S)
        assert sorted(removed) == sorted([old, fresh, gone])
        assert used.exists() and mine.exists()
        whpx._touch(old)
        old.write_text("")
        os.utime(old, (now - 7200, now - 7200))
        assert whpx.prune_store(now) == []
        assert whpx.bundled_qemu_dir().exists()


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
    def test_dumps_from_the_host_over_tcp(self, store: Path) -> None:
        vm = _vm(kdump=False)
        assert not host_dump.kdump_wanted(vm)
        assert host_dump.kdump_wanted(_vm(kdump=True))
        args = host_dump.qemu_args(vm)
        port = whpx.qmp_port(vm) + 300
        assert f"tcp:127.0.0.1:{port},server=on,wait=off" in args
        assert "pvpanic" in args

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

    @pytest.mark.parametrize("snapshot", [False, True])
    def test_memory_snapshot_feature(
        self, store: Path, monkeypatch: pytest.MonkeyPatch, snapshot: bool
    ) -> None:
        features = frozenset({"snapshot"} if snapshot else set())
        monkeypatch.setattr(whpx, "qemu_features", _returns(features))
        monkeypatch.delenv("LTVM_WHPX_ACCEL_OPTIONS", raising=False)

        assert bool(mem_snapshot.unsupported(_vm())) is not snapshot
        assert ("snapshot=auto" in whpx.accel()) is snapshot

    def test_snapshot_opt_out(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx, "qemu_features", _returns(frozenset({"snapshot"}))
        )
        monkeypatch.setenv("LTVM_WHPX_ACCEL_OPTIONS", "snapshot=off,hyperv=off")

        assert whpx.accel() == "whpx,snapshot=off,hyperv=off"
        assert "snapshots disabled" in mem_snapshot.unsupported(_vm())[0]

    def test_only_a_snapshot_queue_opts_out_of_pmu_automatically(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx,
            "qemu_features",
            _returns(frozenset({"snapshot", "snapshot-pmu"})),
        )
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

    def test_snapshot_device_support(
        self, store: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            whpx,
            "qemu_features",
            _returns(frozenset({"snapshot", "ivshmem-plain"})),
        )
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

    def test_restore_ignores_old_windows_process_id(self) -> None:
        vm = _vm(backend_pid=101)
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

        monkeypatch.setattr(
            whpx, "qemu_features", _returns(frozenset({"snapshot-pmu"}))
        )
        responses["qom-get"] = False
        responses["whpx-guest-pmu"] = True

        def with_pmu(vm: VMInfo, cmd: str, args: Any = None) -> Any:
            if cmd == "qom-get" and args["property"] == "whpx-guest-pmu":
                return responses["whpx-guest-pmu"]
            return responses[cmd]

        monkeypatch.setattr(mem_snapshot.qmp, "default_qmp", with_pmu)
        (reason,) = mem_snapshot._version_problems([vm], {vm.name: effective})
        assert "cannot save the guest performance monitor" in reason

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

    def test_stage_memory_file(self, store: Path, tmp_path: Path) -> None:
        vm = _vm()
        path = tmp_path / "guest.ram"
        with mem_snapshot._ram_paths(
            [vm], {vm.name: path}, saving=True, floor=0
        ) as staged:
            temp = staged[vm.name]
            assert temp.parent.parent == store
            temp.write_bytes(b"memory")
        assert path.read_bytes() == b"memory"
        assert not temp.exists()

        with mem_snapshot._ram_paths(
            [vm], {vm.name: path}, saving=False, floor=0
        ) as staged:
            temp = staged[vm.name]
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

        def refuse(
            reservation: str, need: int, floor: int, scope: Path, label: str
        ) -> str:
            assert reservation.startswith("snapshot-ram:")
            assert need == ((1024 + 64) * 1024**2 if saving else 6)
            assert floor == 10 * 1024**3
            assert scope.parent == store
            return "cannot reserve WHPX RAM staging"

        monkeypatch.setattr(mem_snapshot, "_space_problem", refuse)
        monkeypatch.setattr(
            mem_snapshot.disk_reserve, "forget", lambda name: None
        )
        with pytest.raises(
            mem_snapshot.SnapshotError, match="WHPX RAM staging"
        ):
            with mem_snapshot._ram_paths(
                [vm], {vm.name: path}, saving=saving, floor=10 * 1024**3
            ):
                pytest.fail("disk admission should precede any RAM transfer")

        assert not list(store.glob(".snapshot-*"))
        assert path.read_bytes() == b"memory"


class TestLaunch:
    @pytest.fixture
    def launched(
        self,
        store: Path,
        monkeypatch: pytest.MonkeyPatch,
        request: pytest.FixtureRequest,
    ) -> tuple[VMInfo, list[str]]:
        seen: list[str] = []
        incoming = getattr(request, "param", False)
        monkeypatch.setattr(
            whpx,
            "qemu_features",
            _returns(frozenset({"snapshot"} if incoming else set())),
        )
        monkeypatch.delenv("LTVM_WHPX_ACCEL_OPTIONS", raising=False)

        def start(vm: Any, argv: list[str], log: Any) -> int:
            seen.extend(argv)
            return 4242

        monkeypatch.setattr(whpx, "host_problem", _returns(None))
        monkeypatch.setattr(whpx, "ensure_qemu", _returns(None))
        monkeypatch.setattr(whpx, "memory_problem", _returns(None))
        monkeypatch.setattr(whpx, "ensure_network", _returns(None))
        monkeypatch.setattr(
            whpx, "cached_kernel", _returns(Path("/mnt/c/s/kernels/vmlinuz-1"))
        )
        monkeypatch.setattr(whpx, "store", _returns(Path("/mnt/c/s")))
        monkeypatch.setattr(whpx, "start", start)
        monkeypatch.setattr(whpx, "pin_vm", _returns(27608))
        monkeypatch.setattr(Path, "exists", _returns(True))
        vm = _vm(mdt_disks=1, nics=[NicSpec(type="tcp")], nic_ips=["10.0.0.5"])
        vm.save()
        qemu_run._start_qemu_whpx(
            vm, "console=ttyS0", Path("/k/vmlinuz"), incoming=incoming
        )
        return vm, seen

    def test_argv(self, launched: tuple[VMInfo, list[str]]) -> None:
        vm, argv = launched
        assert argv[0] == "/mnt/c/qemu/qemu-system-x86_64.exe"
        assert argv[argv.index("-machine") + 1] == "q35"
        assert argv[argv.index("-accel") + 1] == "whpx"
        assert "-incoming" not in argv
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
        assert all("addr.port=44900,reconnect-ms=500" in n for n in netdevs)
        nics = [a for a in argv if a.startswith("virtio-net-pci")]
        assert all(f"host_mtu={whpx.GUEST_MTU}" in n for n in nics)
        assert not any(a.startswith("tap,") for a in argv)

    def test_records_the_pid(self, launched: tuple[VMInfo, list[str]]) -> None:
        vm, _argv = launched
        saved = VMInfo.load(vm.name)
        assert saved.pid == 4242
        assert saved.backend_pid == 27608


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
    def test_names_a_disk_with_no_vm(
        self, store: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ltvm_pkg import vm_commands

        vm = _vm()
        for name in ("co1-single.qcow2", "co1-single-disk1.img"):
            (store / "overlays" / name).write_text("")
        (store / "overlays" / "co9-gone-disk2.img").write_text("")
        assert vm_commands._whpx_orphans({vm.name}) == 1
        out = capsys.readouterr().out
        assert "co9-gone-disk2.img (no VM 'co9-gone'" in out
        assert "co1-single" not in out
