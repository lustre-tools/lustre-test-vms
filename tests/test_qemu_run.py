"""Tests for ltvm_pkg/qemu_run.py: command construction, is_running, kill."""

from __future__ import annotations

import fcntl
import itertools
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    admission,
    host_ksm,
    host_memory,
    host_wait,
    launch_hold,
    launch_waits,
    mem_packing,
    mem_pool,
    meminfo,
    processes,
    qemu_run,
    qemu_scope,
    suite_schedule,
    vm_launch,
    vm_state,
)
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.qemu_run import KFENCE_ARGS, NMI_PANIC_ARGS
from ltvm_pkg.vm_state import VMInfo

# tests/conftest.py stubs these for every test; here are the real ones.
_real_podman_machine_memory = host_memory.podman_machine_memory
_real_live_memory = host_memory.live_memory
_real_guest_memory_budget = host_memory.guest_memory_budget
_real_queue_host = suite_schedule.host


@pytest.fixture(autouse=True)
def _force_linux_host() -> Any:
    """Existing tests assert Linux /proc behaviour; pin is_macos() off.

    These modules branch on the platform so that launches, host memory
    and is_running checks can run on macOS.  These tests drive the Linux
    code paths; without this pin they'd fail when the test runner is
    Darwin.
    """

    def routed_sudo_run(cmd, *, check=True, quiet=False):
        return qemu_run.run(cmd, check=check, capture_output=quiet)

    with (
        patch("ltvm_pkg.admission.is_macos", return_value=False),
        patch("ltvm_pkg.host_memory.is_macos", return_value=False),
        patch("ltvm_pkg.processes.is_macos", return_value=False),
        patch("ltvm_pkg.qemu_run.is_macos", return_value=False),
        patch("ltvm_pkg.vm_launch.is_macos", return_value=False),
        patch("ltvm_pkg.qemu_run.sudo_run", side_effect=routed_sudo_run),
    ):
        yield


@pytest.fixture
def tmp_vmdir(tmp_path: Path) -> Path:
    """Patch VM_DIR, SOCKETS, OVERLAYS so VMInfo paths land in tmp_path."""
    sockets = tmp_path / "sockets"
    overlays = tmp_path / "overlays"
    sockets.mkdir()
    overlays.mkdir()
    with (
        patch("ltvm_pkg.vm_state.VM_DIR", tmp_path),
        patch("ltvm_pkg.vm_state.SOCKETS", sockets),
        patch("ltvm_pkg.vm_state.OVERLAYS", overlays),
    ):
        yield tmp_path


def _x86_args() -> str:
    """What ltvm appends for an x86_64 guest by default."""
    return NMI_PANIC_ARGS + KFENCE_ARGS


def _site_tick(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    conf = tmp / "ltvm.conf"
    conf.write_text(f"[host]\ntick = {setting}\n")
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))


def _site_clock(
    tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    host: str | None,
) -> None:
    """[host] clock = *setting* on a host whose own clock is *host*."""
    if setting is not None:
        conf = tmp / "ltvm.conf"
        conf.write_text(f"[host]\nclock = {setting}\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    if host is not None:
        source = tmp / "current_clocksource"
        source.write_text(f"{host}\n")
        monkeypatch.setattr(qemu_run, "HOST_CLOCKSOURCE", source)


def _make_vm(
    tmp_vmdir: Path,
    *,
    name: str = "co1-single",
    arch: str = "x86_64",
    mem: int = 2048,
    mdt_disks: int = 0,
    ost_disks: int = 0,
    kernel: str = "",
) -> VMInfo:
    """Build a VMInfo and materialise overlay + data disk files."""
    if not kernel:
        kernel = str(tmp_vmdir / "vmlinuz")
        Path(kernel).write_text("")  # real file so Path(vm.kernel) resolves
    vm = VMInfo(
        name=name,
        ip="192.168.100.50",
        tap=f"tap-{name}",
        mac="AA:FC:00:01:02:03",
        vcpus=2,
        mem=mem,
        mdt_disks=mdt_disks,
        ost_disks=ost_disks,
        kernel=kernel,
        arch=arch,
    )
    vm.overlay_path.write_text("")
    for n in range(1, mdt_disks + ost_disks + 1):
        vm.disk_path(n).write_text("")
    return vm


# ── is_running ───────────────────────────────────────────


class TestIsRunning:
    """is_running reads /proc/<pid>/comm to confirm a live qemu process.

    The probe is deliberately os.kill-free: kill(0) returns EPERM when
    the target pid is owned by another user (commonly root, because
    qemu runs as root), which would make an unprivileged `ltvm list`
    misreport every VM as stopped.  /proc/<pid>/comm is world-readable
    on standard Linux and doubles as the PID-reuse guard.
    """

    def test_zero_pid_is_not_running(self) -> None:
        vm = VMInfo(name="x", ip="1.2.3.4", pid=0)
        assert processes.is_running(vm) is False

    def test_negative_pid_is_not_running(self) -> None:
        vm = VMInfo(name="x", ip="1.2.3.4", pid=-1)
        assert processes.is_running(vm) is False

    def test_live_qemu_pid_is_running(self) -> None:
        """A live PID whose /proc/<pid>/comm starts with qemu-system is running."""
        vm = VMInfo(name="x", ip="1.2.3.4", pid=42)
        with patch("ltvm_pkg.processes.Path") as mock_path:
            mock_path.return_value.read_text.return_value = "qemu-system-x86\n"
            assert processes.is_running(vm) is True

    def test_live_qemu_pid_owned_by_other_user_is_running(self) -> None:
        """Regression: `ltvm list` as non-root against a root-owned qemu.

        Before the fix, is_running() called os.kill(pid, 0) first, got
        EPERM (OSError), returned False, and the caller saw "stopped"
        for a clearly-running VM.  The new implementation doesn't touch
        os.kill at all -- only /proc/<pid>/comm.  This test asserts
        that's still true by failing loudly if anyone re-adds os.kill
        back in without handling EPERM.
        """
        vm = VMInfo(name="x", ip="1.2.3.4", pid=42)
        with (
            patch("ltvm_pkg.processes.Path") as mock_path,
            patch(
                "ltvm_pkg.processes.os.kill",
                side_effect=PermissionError("EPERM"),
            ),
        ):
            mock_path.return_value.read_text.return_value = "qemu-system-x86\n"
            assert processes.is_running(vm) is True

    def test_live_pid_but_not_qemu_is_not_running(self) -> None:
        """PID reuse: the pid is live but the process isn't qemu."""
        vm = VMInfo(name="x", ip="1.2.3.4", pid=42)
        with patch("ltvm_pkg.processes.Path") as mock_path:
            mock_path.return_value.read_text.return_value = "bash\n"
            assert processes.is_running(vm) is False

    def test_dead_pid_is_not_running(self) -> None:
        """A dead PID's /proc/<pid>/comm read raises FileNotFoundError."""
        vm = VMInfo(name="x", ip="1.2.3.4", pid=42)
        with patch("ltvm_pkg.processes.Path") as mock_path:
            mock_path.return_value.read_text.side_effect = FileNotFoundError
            assert processes.is_running(vm) is False

    def test_proc_comm_permission_error_is_not_running(self) -> None:
        """Edge case: hardened /proc mounts (hidepid=2) may make comm
        unreadable to non-root even when the process exists.  Treat that
        as 'can't tell, assume not running' rather than crash."""
        vm = VMInfo(name="x", ip="1.2.3.4", pid=42)
        with patch("ltvm_pkg.processes.Path") as mock_path:
            mock_path.return_value.read_text.side_effect = PermissionError
            assert processes.is_running(vm) is False


# ── launch_qemu: command construction ────────────────────


class _LaunchHarness:
    """Intercept subprocess.run / open during launch_qemu.

    Captures the QEMU invocation (the final `subprocess.run(qemu_args, ...)`
    call) so tests can assert on the arg list and the console log path.
    """

    def __init__(self) -> None:
        self.qemu_args: list[str] | None = None
        self.run_calls: list[list[str]] = []

    @property
    def qemu_argv(self) -> list[str] | None:
        """The QEMU command with any sudo prefix removed.

        launch_qemu elevates the launch when it is not already root --
        QEMU writes its pidfile and QMP socket into a root-owned
        directory -- so the captured argv starts with sudo for an
        unprivileged run.
        """
        if self.qemu_args is None:
            return None
        args = self.qemu_args
        args = args[1:] if args and args[0] == "sudo" else args
        # Under KVM the binary is exec'd with its bare name as argv[0]
        # (qemu_run.ksmtuned_visible); return the command from there.
        if args[:2] == ["bash", "-c"]:
            return args[3:]
        return args

    def run(self, cmd, **kwargs):
        """Stand-in for qemu_run.run used by launch_qemu."""
        if isinstance(cmd, list):
            self.run_calls.append(cmd)
        r = MagicMock()
        r.returncode = 0
        r.stdout = ""
        r.stderr = ""
        return r

    def subprocess_run(self, qemu_args, **kwargs):
        """The direct subprocess.run call that actually launches QEMU."""
        self.qemu_args = list(qemu_args)
        r = MagicMock()
        r.returncode = 0
        return r


def _run_launch(
    vm: VMInfo, harness: _LaunchHarness, *, incoming: bool = False
) -> None:
    """Run launch_qemu with all side effects mocked."""
    # Ensure the pidfile write/read round-trip works.
    vm.pid_path.write_text("12345\n")
    with (
        patch("ltvm_pkg.qemu_run.run", side_effect=harness.run),
        patch(
            "ltvm_pkg.qemu_run.subprocess.run",
            side_effect=harness.subprocess_run,
        ),
        patch("ltvm_pkg.qemu_run.is_running", return_value=False),
        # Skip the host-memory budget check so command-construction
        # tests don't depend on the test host's RAM.  See
        # TestMemoryBudgetCheck for direct coverage of the check.
        patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
        patch("ltvm_pkg.qemu_run.time.time", return_value=1700000000),
        # Command construction, not where the guest's cgroup comes from;
        # TestGuestScope covers that.
        patch("ltvm_pkg.qemu_scope._guest_scope", return_value=[]),
        patch.object(VMInfo, "update_pid"),
        patch.object(VMInfo, "update_last_boot"),
    ):
        vm_launch.launch_qemu(vm, incoming=incoming)


class TestLaunchQemuCommand:
    def test_incoming_starts_paused_for_a_memory_snapshot(
        self, tmp_vmdir: Path
    ) -> None:
        """A restore's QEMU waits, paused, for migrate-incoming."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h, incoming=True)
        args = h.qemu_args
        assert args[-3:] == ["-S", "-incoming", "defer"]

    def test_normal_start_is_not_incoming(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        assert "-incoming" not in h.qemu_args
        assert "-S" not in h.qemu_args

    """launch_qemu builds the expected QEMU args for each arch."""

    def test_the_kernels_initramfs_is_passed(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        (tmp_vmdir / "meta.json").write_text('{"kernel_version": "5.14.0-1"}')
        initrd = tmp_vmdir / "initramfs-5.14.0-1.img"
        initrd.write_text("")
        h = _LaunchHarness()
        _run_launch(vm, h)
        assert h.qemu_args is not None
        assert h.qemu_args[h.qemu_args.index("-initrd") + 1] == str(initrd)

    def test_no_initrd_without_an_initramfs(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        assert h.qemu_args is not None
        assert "-initrd" not in h.qemu_args

    def test_x86_64_q35_with_virtio_pci(self, tmp_vmdir: Path) -> None:
        """x86_64 uses our custom binary + q35 machine + PCI devices.

        q35 replaced microvm; see qemu_machine_for_arch docstring for
        the rationale (~300 ms boot cost, enables vfio / hotplug /
        older QEMU compat).
        """
        vm = _make_vm(tmp_vmdir, arch="x86_64", mem=2048)
        h = _LaunchHarness()
        _run_launch(vm, h)
        args = h.qemu_args
        assert args is not None
        assert h.qemu_argv[0].endswith("qemu-system-x86_64")
        assert "-machine" in args
        machine = args[args.index("-machine") + 1]
        assert machine.startswith("q35")
        # virtio-*-pci on the PCI bus
        joined = " ".join(args)
        assert "virtio-blk-pci" in joined
        assert "virtio-net-pci" in joined
        assert "virtio-rng-pci" in joined
        assert "virtio-blk-device" not in joined

    def test_kvm_launch_is_visible_to_ksmtuned(self, tmp_vmdir: Path) -> None:
        """argv[0] is the bare binary name and -enable-kvm is given, so
        ksmtuned's pgrep -f '^qemu-system.*-enable-kvm' finds the guest."""
        vm = _make_vm(tmp_vmdir, arch="x86_64", mem=2048)
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="kvm"):
            _run_launch(vm, h)
        args = h.qemu_args
        assert args is not None
        args = args[1:] if args[0] == "sudo" else args
        at = args.index("bash")
        assert args[at : at + 3] == [
            "bash",
            "-c",
            'exec -a "${0##*/}" "$0" "$@"',
        ]
        assert args[at + 3].endswith("/qemu-system-x86_64")
        assert "-enable-kvm" in args

    def test_tcg_launch_runs_the_binary_directly(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir, arch="x86_64", mem=2048)
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="tcg"):
            _run_launch(vm, h)
        assert h.qemu_args is not None
        assert "bash" not in h.qemu_args and "-enable-kvm" not in h.qemu_args

    def test_aarch64_virt_with_pci(self, tmp_vmdir: Path) -> None:
        """aarch64 uses virt + virtio-*-pci devices."""
        vm = _make_vm(tmp_vmdir, arch="aarch64", mem=4096)
        h = _LaunchHarness()
        _run_launch(vm, h)
        args = h.qemu_args
        assert args is not None
        assert h.qemu_argv[0].endswith("qemu-system-aarch64")
        machine = args[args.index("-machine") + 1]
        assert machine.startswith("virt")
        joined = " ".join(args)
        assert "virtio-blk-pci" in joined
        assert "virtio-net-pci" in joined
        assert "virtio-rng-pci" in joined
        assert "virtio-blk-device" not in joined

    @pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
    def test_vmcoreinfo_device_for_memory_dumps(
        self, tmp_vmdir: Path, arch: str
    ) -> None:
        vm = _make_vm(tmp_vmdir, arch=arch, mem=2048)
        h = _LaunchHarness()
        _run_launch(vm, h)
        args = h.qemu_args or []
        devices = [args[i + 1] for i, a in enumerate(args) if a == "-device"]
        assert devices.count("vmcoreinfo") == 1

    def test_boot_args_contains_ip_name_gateway(self, tmp_vmdir: Path) -> None:
        """The -append arg wires IP/gateway/name into the kernel cmdline."""
        vm = _make_vm(tmp_vmdir)
        vm.ip = "192.168.100.77"
        h = _LaunchHarness()
        _run_launch(vm, h)
        args = h.qemu_args
        append = args[args.index("-append") + 1]
        assert "fc_ip=192.168.100.77" in append
        assert "fc_name=co1-single" in append
        assert "fc_gw=" in append
        assert "root=/dev/vda" in append

    def test_crashkernel_scales_with_memory(self, tmp_vmdir: Path) -> None:
        """With --kdump, low-memory VMs reserve 256M; normal VMs 512M."""
        small = _make_vm(tmp_vmdir, name="small", mem=1024)
        small.kdump = True
        h1 = _LaunchHarness()
        _run_launch(small, h1)
        append_small = h1.qemu_args[h1.qemu_args.index("-append") + 1]
        assert "crashkernel=256M" in append_small
        assert " panic=1 " in append_small
        assert "pvpanic" not in h1.qemu_args

        big = _make_vm(tmp_vmdir, name="big", mem=4096)
        big.kdump = True
        h2 = _LaunchHarness()
        _run_launch(big, h2)
        append_big = h2.qemu_args[h2.qemu_args.index("-append") + 1]
        assert "crashkernel=512M" in append_big

    def test_host_dumps_by_default(
        self,
        tmp_vmdir: Path,
        _isolate_host_dumps: list[tuple[str, int, list[str]]],
    ) -> None:
        """No crashkernel and no kdump; QEMU gets what the host needs to
        dump the guest, and a watcher starts with it."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "crashkernel" not in append
        assert " panic=20 oops=panic " in append
        assert "systemd.mask=kdump.service" in append
        assert "systemd.mask=kdump-tools.service" in append
        pairs = list(zip(h.qemu_args, h.qemu_args[1:]))
        assert ("-device", "vmcoreinfo") in pairs
        assert ("-device", "pvpanic") in pairs
        assert ("-action", "panic=none") in pairs
        watch = str(tmp_vmdir / "sockets" / "co1-single.watch.qmp")
        assert ("-qmp", f"unix:{watch},server=on,wait=off") in pairs
        assert [name for name, _o, _p in _isolate_host_dumps] == ["co1-single"]

    def test_no_pvpanic_on_aarch64(self, tmp_vmdir: Path) -> None:
        """The ISA device is x86's; arm guests are caught on the console."""
        vm = _make_vm(tmp_vmdir, arch="aarch64")
        h = _LaunchHarness()
        _run_launch(vm, h)
        assert "vmcoreinfo" in h.qemu_args
        assert "pvpanic" not in h.qemu_args

    def test_kdump_from_site_config(
        self,
        tmp_vmdir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        _isolate_host_dumps: list[tuple[str, int, list[str]]],
    ) -> None:
        """[crash] kdump = on boots every VM that does not say otherwise
        with kdump, and starts no watcher."""
        conf = tmp_path / "ltvm.conf"
        conf.write_text("[crash]\nkdump = on\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "crashkernel=512M" in append
        assert "pvpanic" not in h.qemu_args
        assert _isolate_host_dumps == []
        vm.kdump = False
        h = _LaunchHarness()
        _run_launch(vm, h)
        assert "pvpanic" in h.qemu_args

    def test_console_ttyAMA0_on_aarch64(self, tmp_vmdir: Path) -> None:
        """aarch64 uses ttyAMA0; x86 uses ttyS0."""
        arm = _make_vm(tmp_vmdir, name="arm", arch="aarch64")
        h = _LaunchHarness()
        _run_launch(arm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "console=ttyAMA0" in append

        x86 = _make_vm(tmp_vmdir, name="x86", arch="x86_64")
        h2 = _LaunchHarness()
        _run_launch(x86, h2)
        append2 = h2.qemu_args[h2.qemu_args.index("-append") + 1]
        assert "console=ttyS0" in append2

    def test_single_nic_baseline_unchanged(self, tmp_vmdir: Path) -> None:
        """A VM with no --nic produces a single virtio-net-pci device,
        exactly as before the feature.  Regression guard against
        inadvertently changing the default single-NIC wiring.
        """
        vm = _make_vm(tmp_vmdir)  # vm.nics == []
        h = _LaunchHarness()
        _run_launch(vm, h)
        joined = " ".join(h.qemu_args)
        # Exactly one netdev and one virtio-net-pci -- the mgmt NIC.
        assert joined.count("-netdev") == 1
        assert joined.count("virtio-net-pci") == 1
        # No fc_nics= on the cmdline when no extras are requested.
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nics=" not in append

    def test_extra_nics_emit_one_device_each(self, tmp_vmdir: Path) -> None:
        """Each --nic tcp adds one tap netdev + one virtio-net-pci.

        IDs are net1, net2, ... and correspond to eth1, eth2 in the
        guest.  MAC and ifname are distinct per NIC.
        """
        vm = _make_vm(tmp_vmdir, name="co1-two")
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        h = _LaunchHarness()
        _run_launch(vm, h)
        joined = " ".join(h.qemu_args)
        # 1 mgmt + 2 extras = 3 netdevs and 3 virtio-net-pci devices.
        assert joined.count("-netdev") == 3
        assert joined.count("virtio-net-pci") == 3
        # net1 and net2 appear with matching id/netdev pairs.
        assert "id=net1" in joined
        assert "id=net2" in joined
        assert "netdev=net1" in joined
        assert "netdev=net2" in joined

    def test_fork_cluster_advertises_speed_on_its_lnet_nic(self, tmp_vmdir):
        vm = _make_vm(tmp_vmdir)
        vm.ip = "10.77.0.100"
        vm.fork_ram = str(tmp_vmdir / "ram")
        vm.fork_network = str(tmp_vmdir / "lan")
        vm.eth0_speed = 25000
        vm.save()
        h = _LaunchHarness()
        _run_launch(vm, h)
        management = next(a for a in h.qemu_args if "netdev=net0," in a)
        lnet = next(a for a in h.qemu_args if "netdev=forklan," in a)
        assert "speed=25000,duplex=full" in lnet
        assert "speed=" not in management
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nic_ips=10.77.0.100" in append

    @pytest.mark.parametrize("no_ksm", [False, True])
    def test_ksm_merges_a_forks_private_memory(self, tmp_vmdir, no_ksm):
        vm = _make_vm(tmp_vmdir)
        vm.fork_ram = str(tmp_vmdir / "ram")
        vm.fork_mb = 300
        vm.no_ksm = no_ksm
        vm.save()
        h = _LaunchHarness()
        _run_launch(vm, h, incoming=True)
        wrapped = list(host_ksm.MERGE_ALL) == h.qemu_args[:3]
        assert wrapped is not no_ksm
        merge = "off" if no_ksm else "on"
        assert f",merge={merge},share=off," in " ".join(h.qemu_args)
        # Its budget is measured, so it is never stretched by overcommit.
        assert vm.unmerged_ram

    @pytest.mark.skipif(
        sys.platform != "linux",
        reason="prctl is Linux only",
    )
    def test_merge_all_runs_the_command(self) -> None:
        done = subprocess.run(
            [*host_ksm.MERGE_ALL, "echo", "a b", "c"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert done.stdout == "a b c\n"

    def test_a_stopped_fork_starts_on_ram_of_its_own(self, tmp_vmdir):
        vm = _make_vm(tmp_vmdir)
        ram = tmp_vmdir / "ram"
        ram.write_bytes(b"template")
        vm.fork_ram = str(ram)
        vm.fork_mb = 300
        vm.save()
        h = _LaunchHarness()
        _run_launch(vm, h)
        joined = " ".join(h.qemu_args)
        assert f"memory-backend-ram,id=pc.ram,size={vm.mem}M" in joined
        assert "memory-backend=pc.ram" in joined
        assert str(ram) not in joined
        assert "-incoming" not in h.qemu_args
        assert VMInfo.load(vm.name).fork_mb == vm.mem

    def test_extra_nic_taps_created(self, tmp_vmdir: Path) -> None:
        """Pre-launch: each extra NIC gets an ip-tuntap-add + master + up."""
        vm = _make_vm(tmp_vmdir, name="co1-two")
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        h = _LaunchHarness()
        _run_launch(vm, h)
        # Collect the set of TAP names that were created
        added = set()
        for call in h.run_calls:
            if len(call) >= 5 and call[1:4] == ["tuntap", "add", "dev"]:
                added.add(call[4])
        # mgmt + 2 extras
        assert len(added) == 3

    def test_fc_nics_cmdline_single_extra(self, tmp_vmdir: Path) -> None:
        """--nic tcp threads through to fc_nics=tcp on the kernel cmdline."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp")]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nics=tcp" in append

    def test_fc_nics_cmdline_two_extras(self, tmp_vmdir: Path) -> None:
        """Two --nic tcp yields fc_nics=tcp,tcp in order."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nics=tcp,tcp" in append

    def test_kernel_args_come_last(self, tmp_vmdir: Path) -> None:
        """After ltvm's own, so crashkernel= and the like take the
        user's value."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp")]
        vm.kernel_args = "crashkernel=1G kasan_multi_shot"
        vm.guest_reclaim = False
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert append.endswith(
            f" fc_nics=tcp{_x86_args()} quiet crashkernel=1G kasan_multi_shot"
        )

    def test_no_kernel_args_leaves_cmdline_as_before(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.guest_reclaim = False
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert append.endswith(f" fc_name=co1-single{_x86_args()} quiet")

    def test_boots_quiet_before_the_users_args(self, tmp_vmdir: Path) -> None:
        """The kernel's boot log stays off the serial console, but a
        loglevel= of the user's comes after `quiet`, so it wins."""
        vm = _make_vm(tmp_vmdir)
        vm.kernel_args = "loglevel=8"
        vm.guest_reclaim = False
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert append.endswith(" quiet loglevel=8")
        # journald still forwards, so a boot keeps writing the console.
        assert "systemd.journald.forward_to_console=1" in append

    def test_x86_boots_with_nmi_panic(self, tmp_vmdir: Path) -> None:
        """An NMI from the host must panic a guest that no longer
        answers ssh, so the knobs are set from boot."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert " unknown_nmi_panic " in append
        assert "sysctl.kernel.panic_on_unrecovered_nmi=1" in append

    @pytest.mark.parametrize(
        "accel,ticks",
        [("kvm", True), ("tcg", False), ("hvf", False)],
    )
    def test_kvm_guest_boots_with_a_periodic_tick(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        accel: str,
        ticks: bool,
    ) -> None:
        """tick = periodic gives nohz=off on x86 KVM only: measured
        there, and under TCG or HVF a 1000 Hz tick per vCPU is a
        different cost."""
        _site_tick(tmp_vmdir, monkeypatch, "periodic")
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value=accel):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert (" nohz=off" in append) == ticks

    @pytest.mark.parametrize(
        "setting,ticks",
        [
            (None, False),
            ("auto", False),
            ("tickless", False),
            ("periodic", True),
            ("bogus", False),
        ],
    )
    def test_tick_follows_site_config(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        setting: str | None,
        ticks: bool,
    ) -> None:
        """Tickless unless [host] tick = periodic in /etc/ltvm.conf; a
        value it does not know falls back to auto."""
        if setting is not None:
            _site_tick(tmp_vmdir, monkeypatch, setting)
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="kvm"):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert (" nohz=off" in append) == ticks

    def test_bad_tick_setting_warns_once(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        conf = tmp_vmdir / "ltvm.conf"
        conf.write_text("[host]\ntick = sometimes\n")
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
        monkeypatch.setattr(qemu_run, "_host_settings_warned", set())
        assert qemu_run.periodic_tick() is False
        assert qemu_run.periodic_tick() is False
        err = capsys.readouterr().err
        assert err.count("ignoring [host] tick") == 1
        assert "'sometimes'" in err

    def test_users_nohz_comes_after_ltvms(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--kernel-args nohz=on wins, since the last nohz= does."""
        _site_tick(tmp_vmdir, monkeypatch, "periodic")
        vm = _make_vm(tmp_vmdir)
        vm.kernel_args = "nohz=on"
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="kvm"):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert append.index(" nohz=off") < append.index(" nohz=on")

    @pytest.mark.parametrize(
        "setting,host,tsc",
        [
            (None, "tsc", True),
            ("auto", "tsc", True),
            (None, "hpet", False),
            (None, "hyperv_clocksource_tsc_page", False),
            (None, None, False),
            ("kvm-clock", "tsc", False),
            ("tsc", "hpet", True),
            ("tsc", None, True),
            ("bogus", "tsc", True),
            ("bogus", "hpet", False),
        ],
    )
    def test_guest_clock_follows_the_hosts(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        setting: str | None,
        host: str | None,
        tsc: bool,
    ) -> None:
        """An x86 KVM guest reads the TSC for its clock when the host
        does; [host] clock in /etc/ltvm.conf says otherwise, and a
        value it does not know falls back to auto."""
        _site_clock(tmp_vmdir, monkeypatch, setting, host)
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="kvm"):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert (" clocksource=tsc tsc=reliable" in append) == tsc

    @pytest.mark.parametrize(
        "arch,accel",
        [("x86_64", "tcg"), ("x86_64", "hvf"), ("aarch64", "kvm")],
    )
    def test_tsc_clock_is_for_x86_kvm_guests(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        arch: str,
        accel: str,
    ) -> None:
        """kvm-clock is what the TSC replaces, and only an x86 KVM
        guest has it."""
        _site_clock(tmp_vmdir, monkeypatch, "tsc", "tsc")
        vm = _make_vm(tmp_vmdir, arch=arch)
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value=accel):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "clocksource" not in append

    def test_users_clocksource_comes_after_ltvms(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--kernel-args clocksource=kvm-clock wins, since the last
        clocksource= does."""
        _site_clock(tmp_vmdir, monkeypatch, None, "tsc")
        vm = _make_vm(tmp_vmdir)
        vm.kernel_args = "clocksource=kvm-clock"
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="kvm"):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert append.index(" clocksource=tsc") < append.index(
            " clocksource=kvm-clock"
        )

    def test_bad_clock_setting_warns_once(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _site_clock(tmp_vmdir, monkeypatch, "fast", "tsc")
        monkeypatch.setattr(qemu_run, "_host_settings_warned", set())
        assert qemu_run.tsc_clock() is True
        assert qemu_run.tsc_clock() is True
        err = capsys.readouterr().err
        assert err.count("ignoring [host] clock") == 1
        assert "'fast'" in err

    def test_host_arguments_come_before_the_users(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.kernel_args = "user=1"
        args = qemu_run._boot_args(vm, " clock=1", " memory=1 other=1")
        assert args.endswith(
            f"{NMI_PANIC_ARGS}{KFENCE_ARGS} clock=1 quiet memory=1 other=1 user=1"
        )

    def test_aarch64_gets_no_tick_args(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir, arch="aarch64")
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value="kvm"):
            _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "nohz" not in append

    def test_fc_nic_ips_carry_no_prefix(self, tmp_vmdir: Path) -> None:
        """fc_nic_ips= stays bare dotted quads.  An image older than
        fc_nic_prefixes appends its own '/24'; a '/24' already in the
        value would make its `ip addr add` fail silently."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("softroce"), NicSpec.parse("softroce")]
        vm.nic_ips = ["172.16.100.33", "172.16.100.34"]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nic_ips=172.16.100.33,172.16.100.34" in append
        assert "/24," not in append

    def test_fc_nic_prefixes_parallel_to_fc_nic_ips(
        self, tmp_vmdir: Path
    ) -> None:
        """The prefix length travels in its own index-matched array."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        vm.nic_ips = ["172.16.100.33", "172.16.100.34"]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nic_prefixes=24,24" in append

    @pytest.mark.parametrize("distinct", [False, True])
    def test_explicit_nic_options_have_complete_boot_arrays(
        self, tmp_vmdir: Path, distinct: bool
    ) -> None:
        """QEMU receives every explicit value once in the saved NIC order."""
        vm = _make_vm(tmp_vmdir)
        second4 = "198.51.100.0/28" if distinct else "192.0.2.0/27"
        second6 = "2001:db8:2::/112" if distinct else "2001:db8:1::/120"
        vm.nics = [
            NicSpec.parse(
                "tcp:net=tcp7,subnet=192.0.2.0/27,subnet6=2001:db8:1::/120"
            ),
            NicSpec.parse(f"tcp:net=tcp7,subnet={second4},subnet6={second6}"),
        ]
        vm.nic_ips = [
            "192.0.2.10",
            "198.51.100.11" if distinct else "192.0.2.11",
        ]
        vm.nic_ip6s = [
            "2001:db8:1::10",
            "2001:db8:2::11" if distinct else "2001:db8:1::11",
        ]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        fields = [word for word in append.split() if word.startswith("fc_")]
        assert fields == [
            f"fc_ip={vm.ip}",
            f"fc_gw={qemu_run.GATEWAY}",
            f"fc_name={vm.name}",
            "fc_nics=tcp,tcp",
            f"fc_nic_ips={','.join(vm.nic_ips)}",
            "fc_nic_prefixes=" + ("27,28" if distinct else "27,27"),
            f"fc_nic_ip6s={','.join(vm.nic_ip6s)}",
            "fc_nic_ip6_prefixes=" + ("120,112" if distinct else "120,120"),
            "fc_nic_nets=tcp7,tcp7",
        ]

    def test_explicit_nic_names_preserve_automatic_slots(
        self, tmp_vmdir: Path
    ) -> None:
        """Empty name slots reach the guest without shifting a later NIC."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [
            NicSpec.parse(spec) for spec in ("tcp", "tcp:net=tcp7", "softroce")
        ]
        vm.nic_ips = ["192.0.2.10", "192.0.2.11", "192.0.2.12"]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        fields = [word for word in append.split() if word.startswith("fc_")]
        assert fields == [
            f"fc_ip={vm.ip}",
            f"fc_gw={qemu_run.GATEWAY}",
            f"fc_name={vm.name}",
            "fc_nics=tcp,tcp,softroce",
            "fc_nic_ips=192.0.2.10,192.0.2.11,192.0.2.12",
            "fc_nic_prefixes=24,24,24",
            "fc_nic_nets=,tcp7,",
        ]

    def test_default_nics_keep_complete_boot_arrays(
        self, tmp_vmdir: Path
    ) -> None:
        """The existing layout retains its fields without a new name parameter."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("softroce")]
        vm.nic_ips = ["192.0.2.10", "192.0.2.11"]
        vm.nic_ip6s = ["2001:db8:1::10", "2001:db8:1::11"]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        fields = [word for word in append.split() if word.startswith("fc_")]
        assert fields == [
            f"fc_ip={vm.ip}",
            f"fc_gw={qemu_run.GATEWAY}",
            f"fc_name={vm.name}",
            "fc_nics=tcp,softroce",
            "fc_nic_ips=192.0.2.10,192.0.2.11",
            "fc_nic_prefixes=24,24",
            "fc_nic_ip6s=2001:db8:1::10,2001:db8:1::11",
            "fc_nic_ip6_prefixes=64,64",
        ]

    def test_fc_nic_ip6s_carries_the_full_addresses(
        self, tmp_vmdir: Path
    ) -> None:
        """The extras' IPv6 addresses ride their own parallel array,
        at their full 39-character width."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("softroce"), NicSpec.parse("softroce")]
        vm.nic_ips = ["172.16.100.33", "172.16.100.34"]
        vm.nic_ip6s = [
            "fd17:2016:1000:f100:f172:f016:f100:f033",
            "fd17:2016:1000:f100:f172:f016:f100:f034",
        ]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert (
            "fc_nic_ip6s=fd17:2016:1000:f100:f172:f016:f100:f033,"
            "fd17:2016:1000:f100:f172:f016:f100:f034" in append
        )
        assert "fc_nic_ip6_prefixes=64,64" in append

    def test_no_ip6_arrays_without_nic_ip6s(self, tmp_vmdir: Path) -> None:
        """A VM created before the extras carried IPv6 gets neither
        parameter, so its cmdline is unchanged."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp")]
        vm.nic_ips = ["172.16.100.33"]
        vm.nic_ip6s = []
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nic_ip6s" not in append
        assert "fc_nic_ip6_prefixes" not in append

    def test_cmdline_stays_inside_command_line_size(
        self, tmp_vmdir: Path
    ) -> None:
        """Three extra NICs add about 40 characters each; the whole
        cmdline must stay well inside COMMAND_LINE_SIZE (2048)."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [
            NicSpec.parse("softroce"),
            NicSpec.parse("softroce"),
            NicSpec.parse("softroce"),
        ]
        vm.nic_ips = [
            "172.16.100.233",
            "172.16.100.234",
            "172.16.100.235",
        ]
        vm.nic_ip6s = [
            "fd17:2016:1000:f100:f172:f016:f100:f233",
            "fd17:2016:1000:f100:f172:f016:f100:f234",
            "fd17:2016:1000:f100:f172:f016:f100:f235",
        ]
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert len(append) < 2048

    @pytest.mark.parametrize("size", [2047, 2048])
    @pytest.mark.parametrize("multibyte", [False, True])
    def test_complete_cmdline_byte_boundary(
        self,
        tmp_vmdir: Path,
        capsys: pytest.CaptureFixture[str],
        size: int,
        multibyte: bool,
    ) -> None:
        """Eight full-width IPv6 NIs leave only the real remaining byte budget."""
        vm = _make_vm(tmp_vmdir, name="v" * 63)
        vm.tap = "tap-limit"
        vm.nics = [NicSpec.parse("softroce:net=o2ib65535")] * 8
        vm.nic_ips = [f"203.0.113.{100 + index}" for index in range(8)]
        vm.nic_ip6s = [
            f"2001:0db8:1234:1234:f203:f000:f113:f{100 + index:03d}"
            for index in range(8)
        ]
        before = _LaunchHarness()
        _run_launch(vm, before)
        assert before.qemu_args is not None
        base = before.qemu_args[before.qemu_args.index("-append") + 1]
        remaining = size - len(base.encode("utf-8")) - len(" debug=")
        assert remaining > 0
        # UTF-8 width, rather than Python character count, sets the limit.
        payload = (
            "ä" * (remaining // 2) + "a" * (remaining % 2)
            if multibyte
            else "a" * remaining
        )
        vm.kernel_args = "debug=" + payload
        assert len(vm.kernel_args) <= 1024
        after = _LaunchHarness()
        if size == 2047:
            _run_launch(vm, after)
            assert after.qemu_args is not None
            complete = after.qemu_args[after.qemu_args.index("-append") + 1]
            assert complete == base + " " + vm.kernel_args
            assert len(complete.encode("utf-8")) == 2047
        else:
            # A rejected complete request must not delete TAPs or run QEMU.
            with pytest.raises(SystemExit):
                _run_launch(vm, after)
            assert after.run_calls == []
            assert after.qemu_args is None
            assert (
                "2048 bytes; the limit is 2047 bytes" in capsys.readouterr().err
            )

    def test_invalid_utf8_cmdline_has_checked_failure(
        self,
        tmp_vmdir: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A stored or CLI surrogate must fail before any host network command."""
        vm = _make_vm(tmp_vmdir)
        vm.kernel_args = "debug=\udcff"
        harness = _LaunchHarness()
        with pytest.raises(SystemExit):
            _run_launch(vm, harness)
        assert harness.run_calls == []
        assert harness.qemu_args is None
        assert "not valid UTF-8" in capsys.readouterr().err

    def test_no_prefixes_without_nic_ips(self, tmp_vmdir: Path) -> None:
        """An old .info with NICS but no NIC_IPS emits neither array,
        so rc.local just brings the interfaces up as it always did."""
        vm = _make_vm(tmp_vmdir)
        vm.nics = [NicSpec.parse("tcp")]
        vm.nic_ips = []
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nics=tcp" in append
        assert "fc_nic_ips=" not in append
        assert "fc_nic_prefixes=" not in append

    def test_no_nic_arrays_on_single_nic_cmdline(self, tmp_vmdir: Path) -> None:
        """Regression bar: a VM with no --nic gets the same cmdline as
        before this change."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        append = h.qemu_args[h.qemu_args.index("-append") + 1]
        assert "fc_nic_ips=" not in append
        assert "fc_nic_prefixes=" not in append

    def test_data_disks_emit_device_and_drive(self, tmp_vmdir: Path) -> None:
        """mdt+ost disks produce paired -device/-drive args, 1-indexed."""
        vm = _make_vm(tmp_vmdir, mdt_disks=1, ost_disks=2)
        h = _LaunchHarness()
        _run_launch(vm, h)
        joined = " ".join(h.qemu_args)
        for n in (1, 2, 3):
            assert f"drive=disk{n}" in joined
            assert f"id=disk{n}" in joined
        # Exactly 3 data disks plus the rootfs drive
        drive_count = joined.count("-drive")
        assert drive_count == 4

    def test_missing_data_disk_errors(self, tmp_vmdir: Path) -> None:
        """launch_qemu die()s (SystemExit) if a backing disk is missing."""
        vm = _make_vm(tmp_vmdir, mdt_disks=1)
        vm.disk_path(1).unlink()
        h = _LaunchHarness()
        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run", side_effect=h.subprocess_run
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
        ):
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(vm)

    def test_missing_overlay_errors(self, tmp_vmdir: Path) -> None:
        """No overlay -> die() before spawning qemu."""
        vm = _make_vm(tmp_vmdir)
        vm.overlay_path.unlink()
        with patch("ltvm_pkg.qemu_run.is_running", return_value=False):
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(vm)

    def test_missing_kernel_errors(self, tmp_vmdir: Path) -> None:
        """Empty vm.kernel -> die() with a helpful message."""
        vm = _make_vm(tmp_vmdir)
        vm.kernel = ""
        h = _LaunchHarness()
        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run", side_effect=h.subprocess_run
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
        ):
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(vm)

    def test_running_vm_short_circuits(self, tmp_vmdir: Path) -> None:
        """launch_qemu on an already-running VM is a no-op (no qemu spawn)."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run", side_effect=h.subprocess_run
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=True),
        ):
            vm_launch.launch_qemu(vm)
        assert h.qemu_args is None

    def test_tap_setup_sequence(self, tmp_vmdir: Path) -> None:
        """Before qemu launch: del-old-tap, flush-arp, add-tap, master, up."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        _run_launch(vm, h)
        # Each element is the full argv; look for the expected verbs in order
        verbs = [c[1:4] for c in h.run_calls if len(c) >= 4]
        # del + neigh flush are the first two
        assert ["link", "del", vm.tap] in verbs
        # tuntap add + link set master + link set up all present
        flat = [tuple(c) for c in h.run_calls]
        assert any("tuntap" in c and "add" in c for c in flat)
        assert any("master" in c for c in flat)

    def test_tap_rollback_on_failure(self, tmp_vmdir: Path) -> None:
        """If launch fails after TAP creation, the TAP is torn back down."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()

        # Simulate qemu-system-x86_64 failing (returncode != 0 -> die()).
        def bad_qemu(args, **kwargs):
            r = MagicMock()
            r.returncode = 1
            return r

        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch("ltvm_pkg.qemu_run.subprocess.run", side_effect=bad_qemu),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
        ):
            with pytest.raises(SystemExit):
                vm_launch.launch_qemu(vm)
        # Two "link del <tap>" calls: initial stale cleanup + rollback
        del_calls = [
            c
            for c in h.run_calls
            if len(c) >= 3 and c[:3] == ["ip", "link", "del"] and c[3] == vm.tap
        ]
        assert len(del_calls) >= 2, (
            f"expected rollback to tear down TAP, saw: {h.run_calls}"
        )

    def test_pidfile_appears_late_no_rollback(self, tmp_vmdir: Path) -> None:
        """-daemonize may return before child writes pidfile; we poll briefly."""
        vm = _make_vm(tmp_vmdir)
        # Pidfile is *not* present when subprocess.run returns; only after
        # one or two poll iterations does the daemonized child create it.
        vm.pid_path.unlink(missing_ok=True)
        h = _LaunchHarness()

        sleep_calls = {"n": 0}

        def fake_sleep(_):
            sleep_calls["n"] += 1
            if sleep_calls["n"] == 2:
                vm.pid_path.write_text("4242\n")

        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run", side_effect=h.subprocess_run
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
            patch("ltvm_pkg.qemu_run.time.sleep", side_effect=fake_sleep),
            patch("ltvm_pkg.qemu_run.time.time", return_value=1700000000),
            patch.object(VMInfo, "update_pid"),
            patch.object(VMInfo, "update_last_boot"),
        ):
            vm_launch.launch_qemu(vm)
        assert sleep_calls["n"] >= 1


class TestForceTcg:
    """LTVM_FORCE_TCG=1 selects software emulation and a concrete CPU.

    Some guest kernels need a translation granule the host hypervisor
    cannot provide -- Apple Silicon has no 64 KiB granule, so a
    CONFIG_ARM64_64K_PAGES guest dies in early MMU setup under HVF with
    no console output at all.  Falling back to TCG is the only way to
    boot such a guest.
    """

    @pytest.mark.parametrize(
        "system,host,arch,want",
        [
            ("Linux", "x86_64", "x86_64", "kvm"),
            ("Linux", "aarch64", "aarch64", "kvm"),
            ("Darwin", "arm64", "aarch64", "hvf"),
            ("Darwin", "x86_64", "x86_64", "hvf"),
            ("Linux", "x86_64", "aarch64", "tcg"),
            ("Darwin", "arm64", "x86_64", "tcg"),
        ],
    )
    def test_accelerator(
        self,
        monkeypatch: pytest.MonkeyPatch,
        system: str,
        host: str,
        arch: str,
        want: str,
    ) -> None:
        monkeypatch.delenv("LTVM_FORCE_TCG", raising=False)
        with (
            patch("platform.system", return_value=system),
            patch("platform.machine", return_value=host),
        ):
            assert vm_state.accel_for(arch) == want
            monkeypatch.setenv("LTVM_FORCE_TCG", "1")
            assert vm_state.accel_for(arch) == "tcg"

    def test_machine_uses_tcg_when_forced(self, monkeypatch: Any) -> None:
        """qemu_machine_for_arch honours the override on both arches."""
        from ltvm_pkg.vm_state import qemu_machine_for_arch

        monkeypatch.setenv("LTVM_FORCE_TCG", "1")
        assert "accel=tcg" in qemu_machine_for_arch("aarch64")
        assert "accel=tcg" in qemu_machine_for_arch("x86_64")

    def test_machine_native_accel_without_override(
        self, monkeypatch: Any
    ) -> None:
        """Unset (or not "1") leaves the existing behaviour alone."""
        from ltvm_pkg.vm_state import qemu_machine_for_arch

        monkeypatch.delenv("LTVM_FORCE_TCG", raising=False)
        machine = qemu_machine_for_arch("aarch64")
        assert machine.startswith("virt,")
        assert "gic-version=max" in machine

    def test_its_off_under_nested_kvm_on_apple(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        """An Apple CPU on a Linux KVM host gets its=off; others keep the ITS.

        Nested KVM under Apple Virtualization loses MSIs routed through
        the ITS and the guest hangs in idle after init.
        """
        import platform

        monkeypatch.delenv("LTVM_FORCE_TCG", raising=False)
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        monkeypatch.setattr(platform, "machine", lambda: "aarch64")
        cpuinfo = tmp_path / "cpuinfo"
        real = vm_state._nested_kvm_on_apple
        monkeypatch.setattr(
            vm_state, "_nested_kvm_on_apple", lambda: real(cpuinfo)
        )

        cpuinfo.write_text("processor\t: 0\nCPU implementer\t: 0x61\n")
        assert vm_state.qemu_machine_for_arch("aarch64") == (
            "virt,accel=kvm,gic-version=max,its=off"
        )
        cpuinfo.write_text("processor\t: 0\nCPU implementer\t: 0x41\n")
        assert vm_state.qemu_machine_for_arch("aarch64") == (
            "virt,accel=kvm,gic-version=max"
        )
        # Under TCG there is no nested GIC to work around.
        cpuinfo.write_text("CPU implementer\t: 0x61\n")
        monkeypatch.setenv("LTVM_FORCE_TCG", "1")
        assert "its=off" not in vm_state.qemu_machine_for_arch("aarch64")

    def test_cpu_model_is_concrete_when_forced(
        self, tmp_vmdir: Path, monkeypatch: Any
    ) -> None:
        """ "-cpu host" is invalid without a hardware accelerator.

        Under TCG the model must be a real one or QEMU refuses to start,
        so the arch-matches-host shortcut has to be skipped.
        """
        monkeypatch.setenv("LTVM_FORCE_TCG", "1")
        vm = _make_vm(tmp_vmdir, arch="aarch64", mem=2048)
        h = _LaunchHarness()
        # qemu_run does "import platform as _platform" inside the
        # function, so patch the module attribute itself.
        with patch("platform.machine", return_value="arm64"):
            _run_launch(vm, h)
        args = h.qemu_args
        assert args is not None
        assert args[args.index("-cpu") + 1] != "host"


class TestLaunchQemuMacos:
    """On macOS, launch_qemu replaces -netdev tap with -netdev stream pointed
    at the socket_vmnet Unix socket.  No host TAPs are created or torn down --
    socket_vmnet multiplexes every guest onto a single shared daemon.
    """

    _SOCK = "/opt/homebrew/var/run/socket_vmnet"

    def _launch_macos(self, vm: VMInfo, h: _LaunchHarness) -> None:
        vm.pid_path.write_text("12345\n")
        with (
            patch("ltvm_pkg.qemu_run.is_macos", return_value=True),
            patch("ltvm_pkg.vm_launch.is_macos", return_value=True),
            patch(
                "ltvm_pkg.qemu_run.socket_vmnet_socket_path",
                return_value=Path(self._SOCK),
            ),
            patch(
                "ltvm_pkg.host_setup.ensure_socket_vmnet_running",
                return_value=None,
            ),
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run",
                side_effect=h.subprocess_run,
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
            patch("ltvm_pkg.qemu_run.time.time", return_value=1700000000),
            patch.object(VMInfo, "update_pid"),
            patch.object(VMInfo, "update_last_boot"),
        ):
            vm_launch.launch_qemu(vm)

    @pytest.mark.parametrize(
        ("macos", "el2", "vgic", "nesting", "want"),
        [
            ("26.6", True, True, False, "apple"),
            # EL2 only when asked for
            ("26.6", True, True, True, "el2"),
            ("15.7", False, True, True, "apple, warned"),
            # Before QEMU 11.1 there was no choice to make
            ("26.6", True, False, False, "apple"),
            ("26.6", True, False, True, "apple, warned"),
            # Apple's GIC needs macOS 15
            ("14.8", False, True, False, "qemu"),
        ],
    )
    def test_arm_hvf_gic_and_nesting(
        self,
        tmp_vmdir: Path,
        capsys: pytest.CaptureFixture[str],
        macos: str,
        el2: bool,
        vgic: bool,
        nesting: bool,
        want: str,
    ) -> None:
        vm = _make_vm(tmp_vmdir, arch="aarch64")
        vm.nesting = nesting
        h = _LaunchHarness()
        with (
            patch("platform.system", return_value="Darwin"),
            patch("platform.machine", return_value="arm64"),
            patch("platform.mac_ver", return_value=(macos, (), "arm64")),
            patch("ltvm_pkg.qemu_run.hvf_el2_supported", return_value=el2),
            patch(
                "ltvm_pkg.qemu_run.qemu_supports_hvf_vgic", return_value=vgic
            ),
        ):
            self._launch_macos(vm, h)
        args = h.qemu_args or []
        machine = args[args.index("-machine") + 1]
        want, _, warned = want.partition(", ")
        assert ("virtualization=on" in machine) is (want == "el2")
        if want == "qemu":
            assert args[args.index("-accel") + 1] == "hvf,kernel-irqchip=off"
            assert machine == "virt,gic-version=max"
        else:
            assert "-accel" not in args
            assert "accel=hvf" in machine
        assert args[args.index("-cpu") + 1] == "host"
        said = "without nested virtualization" in capsys.readouterr().err
        assert said is bool(warned)

    def test_mgmt_nic_uses_stream_unix(self, tmp_vmdir: Path) -> None:
        """-netdev stream,addr.type=unix,addr.path=<socket>,server=off."""
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        self._launch_macos(vm, h)
        joined = " ".join(h.qemu_args or [])
        assert "tap,id=net0" not in joined
        assert (
            f"stream,id=net0,addr.type=unix,addr.path={self._SOCK},server=off"
            in joined
        )
        assert f"mac={vm.mac}" in joined

    def test_no_ip_commands_run(self, tmp_vmdir: Path) -> None:
        """macOS has no TAP/bridge; launch must not shell out to `ip`."""
        vm = _make_vm(tmp_vmdir, name="co1-two")
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        h = _LaunchHarness()
        self._launch_macos(vm, h)
        ip_calls = [c for c in h.run_calls if c and c[0] == "ip"]
        assert ip_calls == [], f"unexpected ip commands on macOS: {ip_calls}"

    def test_extra_nics_share_one_socket(self, tmp_vmdir: Path) -> None:
        """Each extra NIC gets its own -netdev stream entry, all pointed at
        the same socket_vmnet Unix socket (shared L2 fabric).
        """
        vm = _make_vm(tmp_vmdir, name="co1-two")
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        h = _LaunchHarness()
        self._launch_macos(vm, h)
        joined = " ".join(h.qemu_args or [])
        assert joined.count("-netdev") == 3
        assert joined.count(f"addr.path={self._SOCK}") == 3
        assert "id=net0" in joined
        assert "id=net1" in joined
        assert "id=net2" in joined
        assert "virtio-net-pci" in joined

    def test_kill_qemu_no_ip_commands(self, tmp_vmdir: Path) -> None:
        """kill_qemu on macOS must skip `ip link del` / `ip neigh flush`."""
        vm = _make_vm(tmp_vmdir)
        vm.pid = 0  # skip the signal path; exercise teardown only
        h = _LaunchHarness()
        with (
            patch("ltvm_pkg.qemu_run.is_macos", return_value=True),
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch.object(VMInfo, "update_pid"),
        ):
            qemu_run.kill_qemu(vm)
        ip_calls = [c for c in h.run_calls if c and c[0] == "ip"]
        assert ip_calls == [], f"unexpected ip commands on macOS: {ip_calls}"


class TestIsRunningMacos:
    """macOS has no /proc, so is_running asks ps for the command line."""

    def _is_running(self, vm: VMInfo, stdout: str, rc: int = 0) -> bool:
        done = subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")
        with (
            patch("ltvm_pkg.processes.is_macos", return_value=True),
            patch(
                "ltvm_pkg.processes.subprocess.run", return_value=done
            ) as run,
        ):
            result = processes.is_running(vm)
        assert "comm=" not in run.call_args.args[0]
        return result

    def test_long_qemu_path_is_running(self, tmp_vmdir: Path) -> None:
        """ps truncates comm= to 16 chars ("/opt/qemu/bin/qe"), which read
        as "not QEMU" and listed every running VM as stopped."""
        vm = _make_vm(tmp_vmdir)
        vm.pid = 46513
        out = (
            "/opt/qemu/bin/qemu-system-aarch64 -name "
            f"{vm.name} -machine virt,accel=hvf\n"
        )
        assert self._is_running(vm, out)

    def test_other_vm_is_not_running(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid = 46513
        out = "/opt/qemu/bin/qemu-system-aarch64 -name co9-other\n"
        assert not self._is_running(vm, out)

    def test_reused_pid_is_not_running(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid = 46513
        assert not self._is_running(vm, "/usr/bin/python3 foo.py\n")

    def test_dead_pid_is_not_running(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid = 46513
        assert not self._is_running(vm, "", rc=1)


# ── memory budget check ──────────────────────────────────


class TestCgroupMemoryLimit:
    def _tree(
        self, tmp_path: Path, limits: dict[str, str]
    ) -> tuple[Path, Path]:
        root = tmp_path / "cgroup"
        for relative, value in limits.items():
            (root / relative).mkdir(parents=True, exist_ok=True)
            (root / relative / "memory.max").write_text(value + "\n")
        proc = tmp_path / "self-cgroup"
        proc.write_text("0::/user.slice/run.scope\n")
        return proc, root

    def test_the_tightest_of_the_cgroup_and_its_parents(
        self, tmp_path: Path
    ) -> None:
        proc, root = self._tree(
            tmp_path,
            {"user.slice": str(8 << 30), "user.slice/run.scope": "max"},
        )
        assert host_memory._cgroup_memory_limit_mb(proc, root) == 8192

    def test_no_limit_anywhere_is_none(self, tmp_path: Path) -> None:
        proc, root = self._tree(tmp_path, {"user.slice/run.scope": "max"})
        assert host_memory._cgroup_memory_limit_mb(proc, root) == 0

    def test_a_container_sees_its_own_root(self, tmp_path: Path) -> None:
        root = tmp_path / "cgroup"
        root.mkdir()
        (root / "memory.max").write_text(f"{6 << 30}\n")
        proc = tmp_path / "self-cgroup"
        proc.write_text("0::/\n")
        assert host_memory._cgroup_memory_limit_mb(proc, root) == 6144

    def test_unreadable_is_none(self, tmp_path: Path) -> None:
        assert (
            host_memory._cgroup_memory_limit_mb(tmp_path / "no", tmp_path) == 0
        )

    def test_named_cgroup_instead_of_own(self, tmp_path: Path) -> None:
        """relative= reads that cgroup and its parents, not /proc/self's."""
        root = tmp_path / "cg"
        own = root / "app.slice" / "run-x.scope"
        own.mkdir(parents=True)
        (own / "memory.max").write_text(str(10 * 1024**3))
        other = root / "user.slice" / "app.slice"
        other.mkdir(parents=True)
        (other / "memory.max").write_text("max")
        proc = tmp_path / "cgroup"
        proc.write_text("0::/app.slice/run-x.scope\n")
        assert host_memory._cgroup_memory_limit_mb(proc, root) == 10240
        assert (
            host_memory._cgroup_memory_limit_mb(
                proc, root, relative="/user.slice/app.slice"
            )
            == 0
        )


class TestPodmanMachineMemory:
    """podman_machine_memory reads the user's applehv machine files."""

    def _home(self, tmp_path: Path) -> Path:
        machines = tmp_path / ".config/containers/podman/machine"
        (machines / "applehv").mkdir(parents=True)
        (machines / "libkrun").mkdir()
        return machines

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.delenv("SUDO_USER", raising=False)

    def _read(
        self,
        tmp_path: Path,
        macos: bool = True,
        inspected: list[Any] | None = None,
    ) -> list[Any]:
        pw = MagicMock(pw_dir=str(tmp_path))
        with (
            patch("ltvm_pkg.host_memory.is_macos", return_value=macos),
            patch(
                "ltvm_pkg.host_memory.invoking_user",
                return_value=("u", "staff"),
            ),
            patch("ltvm_pkg.host_memory.pwd.getpwnam", return_value=pw),
            patch(
                "ltvm_pkg.host_memory._inspect_podman_machines",
                return_value=inspected or [],
            ),
        ):
            return _real_podman_machine_memory()

    def test_xdg_config_home_is_where_podman_keeps_them(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        xdg = tmp_path / "cfg"
        (xdg / "containers/podman/machine/applehv").mkdir(parents=True)
        (xdg / "containers/podman/machine/applehv/m.json").write_text(
            '{"Resources": {"Memory": 8192}}'
        )
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        assert self._read(tmp_path) == [("podman machine m", 8192)]
        # Under sudo the variable is root's, not the user's.
        monkeypatch.setenv("SUDO_USER", "u")
        assert self._read(tmp_path) == []

    def test_podman_is_asked_when_no_file_is_found(
        self, tmp_path: Path
    ) -> None:
        self._home(tmp_path)
        asked = [("podman machine elsewhere", 6144)]
        with patch("ltvm_pkg.host_memory.os.geteuid", return_value=501):
            assert self._read(tmp_path, inspected=asked) == asked

    def test_counts_each_applehv_machine_at_its_configured_size(
        self, tmp_path: Path
    ) -> None:
        machines = self._home(tmp_path)
        good = '{"Resources": {"CPUs": 8, "Memory": 16384}}'
        (machines / "applehv/podman-machine-default.json").write_text(good)
        # podman's backup, another provider's machine and a torn file
        # are not machines ltvm starts.
        (machines / "applehv/podman-machine-default.json.bak").write_text(good)
        (machines / "libkrun/other.json").write_text(good)
        (machines / "applehv/torn.json").write_text('{"Resources": ')
        assert self._read(tmp_path) == [
            ("podman machine podman-machine-default", 16384)
        ]

    def test_nothing_off_macos(self, tmp_path: Path) -> None:
        machines = self._home(tmp_path)
        (machines / "applehv/m.json").write_text('{"Resources": {"Memory": 1}}')
        assert self._read(tmp_path, macos=False) == []


class TestLiveMemory:
    """live_memory reads what the host has available now."""

    @pytest.mark.usefixtures("reserved_packing")
    def test_macos_reads_the_kernel_level_and_pressure(self) -> None:
        sysctl = [82, 2]
        with (
            patch("ltvm_pkg.host_memory.is_macos", return_value=True),
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=49152),
            patch("ltvm_pkg.mac_host.sysctl_int", side_effect=sysctl),
        ):
            live = _real_live_memory()
        assert live == host_memory.LiveMemory(49152 * 82 // 100, "warning")

    @pytest.mark.parametrize("unused", [6000, None])
    def test_macos_pooled_counts_what_is_unused(
        self, unused: int | None
    ) -> None:
        sysctl = [57, 1]
        with (
            patch("ltvm_pkg.host_memory.is_macos", return_value=True),
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=24576),
            patch("ltvm_pkg.mac_host.sysctl_int", side_effect=sysctl),
            patch("ltvm_pkg.mac_host.available_mb", return_value=unused),
        ):
            live = _real_live_memory()
        want = host_memory.LiveMemory(6000, compressible_mb=24576 * 57 // 100)
        assert live == (want if unused else None)

    @pytest.mark.usefixtures("reserved_packing")
    def test_macos_normal_pressure_is_no_pressure(self) -> None:
        sysctl = [50, 1]
        with (
            patch("ltvm_pkg.host_memory.is_macos", return_value=True),
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=1000),
            patch("ltvm_pkg.mac_host.sysctl_int", side_effect=sysctl),
        ):
            assert _real_live_memory() == host_memory.LiveMemory(500, "")

    def test_linux_reads_memavailable(self) -> None:
        with (
            patch("ltvm_pkg.host_memory.is_macos", return_value=False),
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=7000),
            patch("ltvm_pkg.host_memory._cgroup_limits", return_value=()),
        ):
            assert _real_live_memory() == host_memory.LiveMemory(7000)

    def test_unreadable_is_none(self) -> None:
        with (
            patch("ltvm_pkg.host_memory.is_macos", return_value=False),
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=0),
        ):
            assert _real_live_memory() is None


GIB = 1 << 30
MODES = ["pooled", "measured", "reserved"]


class TestAdmissionInALimitedCgroup:
    """The live check counts what the cgroup the guests run in may still
    use, beside what the host has: past memory.max the kernel kills a
    guest."""

    USER = "/user.slice/user-1000.slice"
    MANAGER = f"{USER}/user@1000.service"
    GUESTS = f"{MANAGER}/ltvm.slice/ltvm-guests.slice"

    @pytest.fixture
    def host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Iterator[Callable[..., None]]:
        """A host of 256 GiB with 200 available and no KSM, whose guests
        get a scope in GUESTS.  Called with the packing mode; limit()
        and guest() add a cgroup limit and a running guest."""
        self.root = tmp_path / "cgroup"
        self.root.mkdir()
        self.proc = tmp_path / "proc"
        self.proc.mkdir()
        self.running: list[VMInfo] = []
        site = tmp_path / "ltvm.conf"
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
        monkeypatch.setattr(host_memory, "_CGROUP_ROOT", self.root)
        monkeypatch.setattr(mem_pool, "CGROUP", self.root)
        monkeypatch.setattr(mem_pool, "PROC", self.proc)
        monkeypatch.setattr(host_memory, "live_memory", _real_live_memory)
        monkeypatch.setattr(
            host_memory,
            "_read_meminfo_mb",
            {"MemTotal": 256 << 10, "MemAvailable": 200 << 10}.__getitem__,
        )
        monkeypatch.setattr(
            admission, "_running_vms", lambda skip="": self.running
        )
        monkeypatch.setattr(admission, "resident_mb", mem_pool.rss_mb)
        monkeypatch.setattr(mem_packing, "pss_mb", mem_pool.rss_mb)
        monkeypatch.setattr(mem_packing, "psi_some_avg10", lambda *a: 0.0)
        monkeypatch.setattr(mem_pool, "ksm_counters", lambda: {"run": 0})
        # The host these tests describe, whatever they run on.
        for module in (mem_packing, host_memory, admission):
            monkeypatch.setattr(module, "is_macos", lambda: False)
        monkeypatch.setattr(host_ksm, "running", lambda: True)

        def mode(packing: str) -> None:
            site.write_text(f"[memory]\npacking = {packing}\n")
            got = mem_packing.settings()
            assert (got.mode if got else "reserved") == packing

        with TestGuestCgroup()._own_scope():
            yield mode

    def _limit(
        self,
        where: str,
        limit: int | str,
        used: int = 0,
        active: int = 0,
        inactive: int = 0,
        slab: int = 0,
    ) -> None:
        d = self.root / where.lstrip("/")
        d.mkdir(parents=True, exist_ok=True)
        (d / "memory.max").write_text(f"{limit}\n")
        (d / "memory.current").write_text(f"{used}\n")
        (d / "memory.stat").write_text(
            f"anon {used}\ninactive_file {inactive}\n"
            f"active_file {active}\nslab_reclaimable {slab}\n"
        )

    def _guest(self, where: str, mem: int, held: int) -> None:
        pid = 900000 + len(self.running)
        d = self.proc / str(pid)
        d.mkdir()
        (d / "cgroup").write_text(f"0::{where}/ltvm-x-{pid}.scope\n")
        pages = (held << 20) // os.sysconf("SC_PAGE_SIZE")
        (d / "statm").write_text(f"{pages} {pages} 0\n")
        self.running.append(
            VMInfo(name=f"vm{pid}", ip="", mem=mem, pid=pid, fork_mb=0)
        )

    @staticmethod
    def _fits(mem: int = 4096) -> bool:
        verdict = admission.live_admits([mem], False)
        assert verdict is not None
        return verdict[0]

    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("where", [GUESTS, MANAGER, "/"])
    def test_a_full_cgroup_or_parent_refuses(
        self, host: Callable[..., None], mode: str, where: str
    ) -> None:
        host(mode)
        assert self._fits()
        self._limit(where, 32 * GIB, 31 * GIB)
        assert not self._fits()
        self._limit(where, 32 * GIB, 8 * GIB)
        assert self._fits()

    @pytest.mark.parametrize("mode", MODES)
    def test_a_limit_beside_the_guests_does_not_count(
        self, host: Callable[..., None], mode: str
    ) -> None:
        host(mode)
        self._limit(f"{self.MANAGER}/app.slice", 16 * GIB, 16 * GIB)
        assert self._fits()

    @pytest.mark.parametrize("limit", ["max", 256 * GIB, 300 * GIB])
    def test_no_limit_leaves_the_hosts_figures(
        self, host: Callable[..., None], limit: int | str
    ) -> None:
        self._limit(self.GUESTS, limit, 255 * GIB)
        assert host_memory.live_memory() == host_memory.LiveMemory(200 << 10)

    @pytest.mark.parametrize("mode", MODES)
    def test_page_cache_is_not_in_use(
        self, host: Callable[..., None], mode: str
    ) -> None:
        """Active as well as inactive, and reclaimable slab: the kernel
        drops them at the limit."""
        host(mode)
        self._limit(
            self.GUESTS,
            32 * GIB,
            32 * GIB,
            active=20 * GIB,
            inactive=2 * GIB,
            slab=1 * GIB,
        )
        assert self._fits()
        live = host_memory.live_memory()
        assert live is not None
        assert [x.room_mb for x in live.limits] == [23 << 10]

    @pytest.mark.parametrize("mode", MODES)
    def test_only_guests_inside_grow_into_it(
        self, host: Callable[..., None], mode: str
    ) -> None:
        host(mode)
        other = self.GUESTS.replace("1000", "1001")
        for _ in range(8):
            self._guest(other, 8192, 1000)
        self._limit(self.GUESTS, 32 * GIB, 0)
        assert self._fits()
        for _ in range(8):
            self._guest(self.GUESTS, 8192, 1000)
        self._limit(self.GUESTS, 32 * GIB, 8 * 1000 << 20)
        assert not self._fits()

    @pytest.mark.parametrize("mode", MODES)
    def test_it_fills_to_the_limit(
        self, host: Callable[..., None], mode: str
    ) -> None:
        """No reserve is held back in the cgroup, which is the host's,
        but what QEMU uses beside the guest's RAM is."""
        host(mode)
        verdict = admission.live_admits([4096], False)
        assert verdict is not None
        need = verdict[1] + mem_pool.QEMU_EXTRA_MB
        self._limit(self.GUESTS, 16 * GIB, 16 * GIB - (need << 20))
        assert self._fits()
        self._limit(self.GUESTS, 16 * GIB, 16 * GIB - (need - 1 << 20))
        assert not self._fits()

    @pytest.mark.parametrize("mode", MODES)
    def test_full_guests_and_their_qemus_fit(
        self, host: Callable[..., None], mode: str
    ) -> None:
        """What a running QEMU uses beside its guest's RAM is charged
        once: as growth, then in memory.current."""
        host(mode)
        extra = mem_pool.QEMU_EXTRA_MB
        held = [2048 + extra, 2048 + extra // 2, 100]
        for mb in held:
            self._guest(self.GUESTS, 2048, mb)
        used = sum(held)
        verdict = admission.live_admits([2048], False)
        assert verdict is not None
        expected = verdict[1]  # of a guest of 2048, in this mode
        still = sum(max(0, expected + extra - mb) for mb in [*held, 0])
        self._limit(self.GUESTS, (used + still) << 20, used << 20)
        assert self._fits(2048)
        self._limit(self.GUESTS, (used + still - 1) << 20, used << 20)
        assert not self._fits(2048)

    @pytest.mark.parametrize("mode", MODES)
    def test_each_new_guest_has_a_qemu(
        self, host: Callable[..., None], mode: str
    ) -> None:
        host(mode)
        verdict = admission.live_admits([2048] * 3, False)
        assert verdict is not None
        room = verdict[1] + 3 * mem_pool.QEMU_EXTRA_MB
        self._limit(self.GUESTS, room << 20)
        verdict = admission.live_admits([2048] * 3, False)
        assert verdict is not None and verdict[0]
        self._limit(self.GUESTS, (room - 1) << 20)
        verdict = admission.live_admits([2048] * 3, False)
        assert verdict is not None and not verdict[0]

    def test_a_guest_in_ltvms_own_cgroup(
        self, host: Callable[..., None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A container: the limit is at its root, and so are the guests."""
        host("pooled")
        monkeypatch.setenv("LTVM_GUEST_SCOPE", "0")
        monkeypatch.setattr(
            qemu_scope, "_PROC_SELF_CGROUP", self.proc / "self-cgroup"
        )
        (self.proc / "self-cgroup").write_text("0::/\n")
        self._limit("/", 32 * GIB, 0)
        assert self._fits()
        for _ in range(4):
            self._guest("", 8192, 0)
        assert not self._fits()

    def test_pressure_keeps_the_limit(
        self, host: Callable[..., None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host("pooled")
        monkeypatch.setattr(mem_packing, "psi_some_avg10", lambda: 99.0)
        self._limit(self.GUESTS, 32 * GIB)
        verdict = admission.live_admits([1024], False)
        assert verdict is not None and not verdict[0]
        assert verdict[3].pressure and verdict[3].limits

    @pytest.mark.parametrize("mode", MODES)
    def test_a_refusal_names_the_limit(
        self, host: Callable[..., None], mode: str, tmp_vmdir: Path
    ) -> None:
        host(mode)
        self._limit(self.GUESTS, 32 * GIB, 31 * GIB)
        shortfall = admission._live_shortfall(_make_vm(tmp_vmdir, mem=4096))
        assert shortfall is not None
        assert (
            f"1024 MiB left of memory.max 32768 MiB in {self.GUESTS}"
            in shortfall.message
        )

    def test_the_limit_is_that_of_the_guest_asked_about(
        self,
        host: Callable[..., None],
        monkeypatch: pytest.MonkeyPatch,
        tmp_vmdir: Path,
    ) -> None:
        """A guest with a passthrough NIC runs as root, in the caller's
        cgroup."""
        host("pooled")
        monkeypatch.setattr(
            qemu_scope, "_PROC_SELF_CGROUP", self.proc / "self-cgroup"
        )
        (self.proc / "self-cgroup").write_text("0::/caller\n")
        self._limit("/caller", 32 * GIB, 31 * GIB)
        vm = _make_vm(tmp_vmdir, mem=4096)
        assert admission._live_shortfall(vm) is None
        vm.nics = [NicSpec(type="passthrough", bdf="0000:01:00.0")]
        shortfall = admission._live_shortfall(vm)
        assert shortfall is not None
        assert "32768 MiB in /caller" in shortfall.message

    @pytest.mark.parametrize("inside", [True, False])
    def test_other_qemus_and_builds_inside_grow_into_it(
        self, host: Callable[..., None], inside: bool
    ) -> None:
        host("pooled")
        where = self.GUESTS if inside else self.GUESTS.replace("1000", "1001")
        self._limit(self.GUESTS, 32 * GIB)
        before = admission.live_headroom()
        d = self.proc / "800000"
        d.mkdir()
        (d / "cgroup").write_text(f"0::{where}/other.scope\n")
        (d / "statm").write_text("0 0 0\n")
        (d / "cmdline").write_text("qemu-system-x86_64\0-m\x008192")
        after = admission.live_headroom()
        assert before is not None and after is not None
        assert before[0] - after[0] == (2048 if inside else 0)

        manager = self.MANAGER if inside else "/user.slice/user-1001.slice"
        scope = self.root / f"{manager}/user.slice/libpod-{'a' * 12}.scope"[1:]
        scope.mkdir(parents=True)
        (scope / "cgroup.procs").write_text("1\n")
        (self.proc / "1").mkdir()
        (self.proc / "1/comm").write_text("make\n")
        (scope / "memory.current").write_text("0\n")
        (scope / "memory.max").write_text(f"{6 * GIB}\n")
        self._limit(self.MANAGER, 32 * GIB)
        built = admission.live_headroom()
        assert built is not None
        assert after[0] - built[0] == (6144 if inside else 0)

    def test_the_queue_plans_and_reports_within_it(
        self, host: Callable[..., None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import host_capacity

        host("pooled")
        monkeypatch.setattr(mem_packing, "cpu_busy", lambda *a, **k: None)
        monkeypatch.setattr(
            host_memory, "guest_memory_budget", _real_guest_memory_budget
        )
        self._limit(self.GUESTS, 32 * GIB, 12 * GIB)
        assert _real_queue_host(100, None, {}, {}).mem == 20 << 10
        report = host_capacity.report(mem=4096)
        assert report["memory"]["free_to_admit_mb"] == 20 << 10
        assert report["admit_now"]["single"] == 4  # with their QEMUs

    def test_the_queue_plans_with_what_its_own_guests_hold(
        self, host: Callable[..., None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host("pooled")
        monkeypatch.setattr(mem_packing, "cpu_busy", lambda *a, **k: None)
        monkeypatch.setattr(
            host_memory, "guest_memory_budget", _real_guest_memory_budget
        )
        self._guest(self.GUESTS, 4096, 4096)
        self._guest(self.GUESTS.replace("1000", "1001"), 4096, 4096)
        for vm in self.running:
            vm.owner_id = "suite-queue:/q"
        self._limit(self.GUESTS, 32 * GIB, 12 * GIB)
        got = _real_queue_host(100, "suite-queue:/q", {}, {})
        assert got.mem == 24 << 10

    def test_a_new_guests_spread_counts_in_the_limit(self) -> None:
        packing = mem_packing.Packing(0.5, 4.0, 10.0, mode="pooled")
        limit = mem_pool.Limit("/a", 16384, 16384)
        new = [(2048, mem_pool.SINGLE, False, True)]
        room = mem_pool.plan(
            200 << 10, 0, [], [], new, packing, True, limits=(limit,)
        )
        assert room.margin > 0
        assert room.room == 16384 - room.margin - mem_pool.QEMU_EXTRA_MB

    def test_what_a_limit_holds(self) -> None:
        root = mem_pool.Limit("/", 1, 1)
        assert root.holds("/") and root.holds("/a/b")
        # Outside the cgroup namespace, whose root is "/".
        assert not root.holds("/../a")
        a = mem_pool.Limit("/a", 1, 1)
        assert a.holds("/a") and a.holds("/a/b")
        assert not a.holds("/ab") and not a.holds("")


class TestMemoryBudgetCheck:
    """_memory_shortfall says when a launch would exceed the host, under
    the reserved count (pooled, the default, is tests/test_mem_pool.py)."""

    @pytest.fixture(autouse=True)
    def _reserved(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._site(tmp_path_factory, monkeypatch, "")

    @pytest.fixture(autouse=True)
    def _no_cgroup_limit(self) -> Iterator[None]:
        with (
            patch(
                "ltvm_pkg.host_memory._cgroup_memory_limit_mb", return_value=0
            ),
            patch("ltvm_pkg.qemu_scope._guest_cgroup", return_value=None),
        ):
            yield

    def test_a_guest_in_its_own_scope_is_bounded_by_that_slice(
        self, tmp_vmdir: Path
    ) -> None:
        """A caller in a capped transient scope does not cap a guest that
        systemd-run moves out of it: the limit read is the guest slice's."""
        vm = _make_vm(tmp_vmdir, mem=2048)
        slice_path = "/user.slice/user-1000.slice/user@1000.service/x.slice"
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=16384),
            patch("ltvm_pkg.qemu_scope._guest_cgroup", return_value=slice_path),
            patch(
                "ltvm_pkg.host_memory._cgroup_memory_limit_mb", return_value=0
            ) as limit,
            patch.object(VMInfo, "all_names", return_value=[]),
        ):
            assert admission._memory_shortfall(vm) is None
        limit.assert_called_once_with(relative=slice_path)

    def test_a_cgroup_limit_below_memtotal_is_the_budget(
        self, tmp_vmdir: Path
    ) -> None:
        """In a container with half the host's memory, a VM that fits the
        host but not the container is refused, and the limit is named."""
        vm = _make_vm(tmp_vmdir, name="big", mem=15360)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=32768),
            patch(
                "ltvm_pkg.host_memory._cgroup_memory_limit_mb",
                return_value=16384,
            ),
            patch.object(VMInfo, "all_names", return_value=[]),
        ):
            shortfall = admission._memory_shortfall(vm)
        assert shortfall is not None
        assert "cgroup memory.max 16384 MiB" in shortfall.message

    def test_a_cgroup_limit_above_memtotal_changes_nothing(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir, mem=2048)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=8192),
            patch(
                "ltvm_pkg.host_memory._cgroup_memory_limit_mb",
                return_value=65536,
            ),
            patch.object(VMInfo, "all_names", return_value=[]),
        ):
            assert admission._memory_shortfall(vm) is None

    def test_passes_when_budget_has_room(self, tmp_vmdir: Path) -> None:
        """Plenty of host RAM, no other VMs -> check returns silently."""
        vm = _make_vm(tmp_vmdir, mem=2048)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=16384),
            patch.object(VMInfo, "all_names", return_value=[]),
        ):
            assert admission._memory_shortfall(vm) is None

    def test_skips_when_meminfo_unreadable(self, tmp_vmdir: Path) -> None:
        """If MemTotal can't be read (e.g. non-Linux test host), don't block."""
        vm = _make_vm(tmp_vmdir, mem=999999)
        with patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=0):
            assert admission._memory_shortfall(vm) is None

    def test_refuses_when_request_exceeds_empty_host(
        self, tmp_vmdir: Path
    ) -> None:
        """No other VMs running, but the request alone busts the budget."""
        vm = _make_vm(tmp_vmdir, name="big", mem=8192)
        with (
            # 8 GiB host -> reserve 25% = 2048 -> budget 6144
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=8192),
            patch.object(VMInfo, "all_names", return_value=[]),
        ):
            shortfall = admission._memory_shortfall(vm)
        assert shortfall is not None
        # No amount of waiting makes room for it.
        assert not shortfall.fits_when_idle
        err = shortfall.message
        assert "not enough host memory" in err
        assert "big" in err
        # No running VMs -> guidance is the smaller-mem hint, not the stop list
        assert "no other VMs are running" in err
        assert "ltvm stop" not in err

    def test_refuses_and_lists_running_vms(self, tmp_vmdir: Path) -> None:
        """Other VMs are eating the budget; the error lists them largest-first."""
        # Build three sibling VMInfo files on disk so all_names() finds them.
        sib_a = _make_vm(tmp_vmdir, name="co1-mds", mem=4096)
        sib_a.save()
        sib_b = _make_vm(tmp_vmdir, name="co1-oss1", mem=2048)
        sib_b.save()
        sib_c = _make_vm(tmp_vmdir, name="co1-oss2", mem=2048)
        sib_c.save()

        new_vm = _make_vm(tmp_vmdir, name="co1-new", mem=4096)

        running_set = {"co1-mds", "co1-oss1", "co1-oss2"}

        def fake_is_running(other: VMInfo) -> bool:
            return other.name in running_set

        with (
            # 10 GiB host -> reserve 25% = 2560 -> budget 7680
            # Committed 4096+2048+2048 = 8192; new wants 4096 -> 12288 > 7680
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=10240),
            patch("ltvm_pkg.qemu_run.is_running", side_effect=fake_is_running),
        ):
            shortfall = admission._memory_shortfall(new_vm)

        assert shortfall is not None
        # Stopping the running VMs would make room, so it is worth waiting.
        assert shortfall.fits_when_idle
        err = shortfall.message
        assert "not enough host memory" in err
        assert "co1-new" in err
        # Running VMs are listed
        for name in ("co1-mds", "co1-oss1", "co1-oss2"):
            assert name in err
        # Suggests stopping VMs
        assert "ltvm stop" in err
        # Largest-first ordering: mds (4096) appears before oss1 (2048)
        assert err.index("co1-mds") < err.index("co1-oss1")

    def test_excludes_self_from_committed_total(self, tmp_vmdir: Path) -> None:
        """A re-launch of an existing VM doesn't double-count its own RAM.

        ``launch_qemu`` short-circuits when the VM is already running, but
        the budget check runs for VMs whose .info file exists with a stale
        PID -- in that case the VM's own ``mem`` must not be added on top
        of the requested ``mem``.
        """
        vm = _make_vm(tmp_vmdir, name="co1-self", mem=4096)
        vm.save()
        # Pretend the saved sibling IS running, but it's the same VM we're
        # launching -- the check should skip it.
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=8192),
            patch("ltvm_pkg.qemu_run.is_running", return_value=True),
        ):
            assert admission._memory_shortfall(vm) is None

    @staticmethod
    def _site(
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
        text: str,
    ) -> None:
        site = tmp_path_factory.mktemp("site") / "ltvm.conf"
        if "packing" not in text:
            if "[memory]\n" in text:
                text = text.replace(
                    "[memory]\n", "[memory]\npacking = reserved\n"
                )
            else:
                text += "[memory]\npacking = reserved\n"
        site.write_text(text)
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
        monkeypatch.setattr(host_memory, "_site_config_warned", set())

    @staticmethod
    def _shortfall_with_running(
        tmp_vmdir: Path, running_mb: list[int], new_mb: int
    ) -> admission._Shortfall | None:
        """Check a new VM on a 12 GiB host (budget 9216 MiB)."""
        for i, mb in enumerate(running_mb):
            _make_vm(tmp_vmdir, name=f"co1-run{i}", mem=mb).save()
        new_vm = _make_vm(tmp_vmdir, name="co1-new", mem=new_mb)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=12288),
            patch(
                "ltvm_pkg.qemu_run.is_running",
                side_effect=lambda o: o.name.startswith("co1-run"),
            ),
        ):
            return admission._memory_shortfall(new_vm)

    def test_overcommit_admits_past_the_budget(
        self,
        tmp_vmdir: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """12288 + 4096 MiB is over the 9216 budget but within 2x it."""
        self._site(tmp_path_factory, monkeypatch, "[memory]\novercommit = 2\n")
        assert self._shortfall_with_running(tmp_vmdir, [4096] * 3, 4096) is None

    def test_overcommit_refuses_past_its_limit(
        self,
        tmp_vmdir: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._site(tmp_path_factory, monkeypatch, "[memory]\novercommit = 2\n")
        shortfall = self._shortfall_with_running(tmp_vmdir, [4096] * 3, 8192)
        assert shortfall is not None
        assert shortfall.fits_when_idle
        assert "overcommit:   2 " in shortfall.message
        assert "may commit 18432 MiB" in shortfall.message
        # 12288 + 8192 - 18432
        assert "shortfall:    2048 MiB" in shortfall.message

    def test_overcommit_does_not_stretch_one_vm(
        self,
        tmp_vmdir: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A VM bigger than the budget never fits, whatever the ratio."""
        self._site(tmp_path_factory, monkeypatch, "[memory]\novercommit = 4\n")
        shortfall = self._shortfall_with_running(tmp_vmdir, [], 12288)
        assert shortfall is not None
        assert not shortfall.fits_when_idle
        assert "shortfall:    3072 MiB" in shortfall.message

    def test_overcommit_defaults_to_one(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A site file without [memory] changes nothing, and says nothing."""
        self._site(
            tmp_path_factory, monkeypatch, "[telemetry]\nenabled = false\n"
        )
        assert host_memory._memory_overcommit() == 1.0
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("value", ["0.5", "lots", "nan", "inf"])
    def test_bad_overcommit_falls_back_and_warns_once(
        self,
        value: str,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._site(
            tmp_path_factory, monkeypatch, f"[memory]\novercommit = {value}\n"
        )
        assert host_memory._memory_overcommit() == 1.0
        assert host_memory._memory_overcommit() == 1.0
        err = capsys.readouterr().err
        assert err.count("warning: ignoring [memory]") == 1

    @pytest.mark.parametrize(
        ("value", "reserve_mb"),
        [("4096", 4096), ("6G", 6144), ("512MiB", 512), ("40%", 4096)],
    )
    def test_reserve_replaces_the_default(
        self,
        value: str,
        reserve_mb: int,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._site(
            tmp_path_factory, monkeypatch, f"[memory]\nreserve = {value}\n"
        )
        assert host_memory._memory_reserve(10240) == reserve_mb
        assert capsys.readouterr().err == ""

    def test_reserve_defaults_to_a_quarter_within_bounds(
        self,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._site(tmp_path_factory, monkeypatch, "[memory]\novercommit = 2\n")
        assert host_memory._memory_reserve(24576) == 6144
        assert host_memory._memory_reserve(2048) == 1024  # floor
        assert host_memory._memory_reserve(131072) == 8192  # cap

    def test_reserve_shrinks_the_budget(
        self,
        tmp_vmdir: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A VM the default budget (9216 MiB) admits is refused once the
        reserve leaves 6144 MiB for guests."""
        self._site(tmp_path_factory, monkeypatch, "[memory]\nreserve = 6G\n")
        shortfall = self._shortfall_with_running(tmp_vmdir, [4096], 4096)
        assert shortfall is not None
        assert "6144 MiB reserve" in shortfall.message
        assert "shortfall:    2048 MiB" in shortfall.message

    @pytest.mark.parametrize("value", ["lots", "-1G", "4T", "100%", "20G"])
    def test_bad_reserve_falls_back_and_warns_once(
        self,
        value: str,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._site(
            tmp_path_factory, monkeypatch, f"[memory]\nreserve = {value}\n"
        )
        assert host_memory._memory_reserve(10240) == 2560
        assert host_memory._memory_reserve(10240) == 2560
        err = capsys.readouterr().err
        assert err.count("warning: ignoring [memory]") == 1

    def test_read_meminfo_parses_memtotal(self, tmp_path: Path) -> None:
        """_read_meminfo_mb returns kB-from-meminfo // 1024 for the named key."""
        file = tmp_path / "meminfo"
        file.write_text(
            "MemTotal:       16777216 kB\n"
            "MemFree:         1048576 kB\n"
            "MemAvailable:    4194304 kB\n"
        )
        with (
            patch.object(meminfo, "MEMINFO", file),
            patch("platform.system", return_value="Linux"),
        ):
            assert host_memory._read_meminfo_mb("MemTotal") == 16384
            assert host_memory._read_meminfo_mb("MemAvailable") == 4096
            assert host_memory._read_meminfo_mb("Bogus") == 0

    def test_podman_machine_counts_against_the_budget(
        self, tmp_vmdir: Path
    ) -> None:
        """Regression (2026-12-01): 24 GiB of guests fit a 48 GiB Mac's
        40 GiB budget, and a 16 GiB podman machine took the rest."""
        _make_vm(tmp_vmdir, name="co1-run", mem=24576).save()
        new_vm = _make_vm(tmp_vmdir, name="co1-new", mem=4096)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=49152),
            patch(
                "ltvm_pkg.qemu_run.is_running",
                side_effect=lambda o: o.name == "co1-run",
            ),
            patch(
                "ltvm_pkg.host_memory.podman_machine_memory",
                return_value=[("podman machine pm", 16384)],
            ),
        ):
            shortfall = admission._memory_shortfall(new_vm)
        assert shortfall is not None
        assert shortfall.fits_when_idle
        assert "podman machine pm" in shortfall.message
        assert "podman machine set --memory" in shortfall.message

    def test_two_machines_and_no_vms_name_no_vm_to_stop(
        self, tmp_vmdir: Path
    ) -> None:
        new_vm = _make_vm(tmp_vmdir, name="co1-new", mem=20480)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=49152),
            patch.object(VMInfo, "all_names", return_value=[]),
            patch(
                "ltvm_pkg.host_memory.podman_machine_memory",
                return_value=[
                    ("podman machine a", 16384),
                    ("podman machine b", 8192),
                ],
            ),
        ):
            shortfall = admission._memory_shortfall(new_vm)
        assert shortfall is not None
        msg = shortfall.message
        assert "0 running VM(s) and 2 podman machine(s)" in msg
        assert "ltvm stop" not in msg
        assert "\ngive the podman machine less" in msg

    def test_no_wait_when_only_the_podman_machine_is_in_the_way(
        self, tmp_vmdir: Path
    ) -> None:
        """Stopping VMs does not shrink the machine, so --wait would
        wait for nothing."""
        new_vm = _make_vm(tmp_vmdir, name="co1-new", mem=30720)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=49152),
            patch.object(VMInfo, "all_names", return_value=[]),
            patch(
                "ltvm_pkg.host_memory.podman_machine_memory",
                return_value=[("podman machine pm", 16384)],
            ),
        ):
            shortfall = admission._memory_shortfall(new_vm)
        assert shortfall is not None
        assert not shortfall.fits_when_idle

    def _live(
        self,
        tmp_vmdir: Path,
        live: host_memory.LiveMemory,
        resident: int | None,
    ) -> admission._Shortfall | None:
        """A 4 GiB VM beside one running 8 GiB VM on a 64 GiB host: the
        committed count always has room."""
        _make_vm(tmp_vmdir, name="co1-run", mem=8192).save()
        new_vm = _make_vm(tmp_vmdir, name="co1-new", mem=4096)
        with (
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=65536),
            patch(
                "ltvm_pkg.qemu_run.is_running",
                side_effect=lambda o: o.name == "co1-run",
            ),
            patch("ltvm_pkg.host_memory.live_memory", return_value=live),
            patch("ltvm_pkg.admission.resident_mb", return_value=resident),
        ):
            return admission._memory_shortfall(new_vm)

    def test_live_room_admits(self, tmp_vmdir: Path) -> None:
        # 20000 available - (8192 - 2192) untouched - 1024 margin = 12976
        assert (
            self._live(tmp_vmdir, host_memory.LiveMemory(20000), 2192) is None
        )

    def test_other_programs_holding_memory_refuse(
        self, tmp_vmdir: Path
    ) -> None:
        """Room in the count, none on the host: the running VM may yet
        fault in 6000 MiB of the 10000 available."""
        shortfall = self._live(tmp_vmdir, host_memory.LiveMemory(10000), 2192)
        assert shortfall is not None
        # Other programs may let go, so --wait is worth it.
        assert shortfall.fits_when_idle
        assert "not enough free host memory" in shortfall.message
        assert "room:         2976 MiB" in shortfall.message

    def test_overcommit_scales_what_guests_may_yet_fault_in(
        self,
        tmp_vmdir: Path,
        tmp_path_factory: pytest.TempPathFactory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Under overcommit (KSM) the admin says guests hold half their
        -m, so 6000 MiB still to come counts as 3000, and a launch the
        count admits is not refused by the live check."""
        self._site(tmp_path_factory, monkeypatch, "[memory]\novercommit = 2\n")
        # 10000 - 6000 / 2 - 1024 = 5976 >= 4096
        assert (
            self._live(tmp_vmdir, host_memory.LiveMemory(10000), 2192) is None
        )

    def test_critical_pressure_refuses_whatever_is_available(
        self, tmp_vmdir: Path
    ) -> None:
        shortfall = self._live(
            tmp_vmdir, host_memory.LiveMemory(60000, "critical"), 8192
        )
        assert shortfall is not None
        assert "memory pressure: critical" in shortfall.message

    def test_warning_pressure_leaves_it_to_the_room(
        self, tmp_vmdir: Path
    ) -> None:
        """A busy Mac sits at warning for hours, often from ltvm's own
        guests; --wait would wait out its whole time for nothing."""
        live = host_memory.LiveMemory(60000, "warning")
        assert self._live(tmp_vmdir, live, 8192) is None

    def test_a_guest_of_unknown_size_counts_whole(
        self, tmp_vmdir: Path
    ) -> None:
        """A root QEMU under hidepid: its 8192 MiB may all be to come,
        so 12000 - 8192 - 1024 leaves too little for 4096."""
        shortfall = self._live(tmp_vmdir, host_memory.LiveMemory(12000), None)
        assert shortfall is not None


class TestLaunchWaitsForMemory:
    """launch_qemu refuses a full host at once, or with a wait waits for it."""

    FULL = admission._Shortfall(
        "not enough host memory to start VM 'co1-single'\n  requested: 2048 MiB",
        fits_when_idle=True,
    )

    def _launch(
        self, vm: VMInfo, answers: Any, *, wait_seconds: int = 0
    ) -> None:
        """Run launch_qemu against a run of budget answers, on a fake clock.

        What it started and how long it slept are left in ``self.started``
        and ``self.slept``, so a test can read them after a refusal too.
        """
        clock = [1000.0]
        self.slept: list[float] = []
        self.started: list[VMInfo] = []

        def sleep(seconds: float) -> None:
            self.slept.append(seconds)
            clock[0] += seconds

        answers = iter(answers)
        with (
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.vm_launch.is_macos", return_value=False),
            patch(
                "ltvm_pkg.admission._memory_shortfall",
                side_effect=lambda _vm, **_kw: next(answers),
            ),
            patch(
                "ltvm_pkg.qemu_run._start_qemu",
                side_effect=lambda vm, **_kw: self.started.append(vm),
            ),
            patch(
                "ltvm_pkg.qemu_run.time.monotonic", side_effect=lambda: clock[0]
            ),
            patch("ltvm_pkg.qemu_run.time.sleep", side_effect=sleep),
        ):
            vm_launch.launch_qemu(vm, wait_seconds=wait_seconds)

    def test_a_full_host_is_refused_at_once(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            self._launch(_make_vm(tmp_vmdir), [self.FULL])
        assert self.slept == []
        err = capsys.readouterr().err
        assert "not enough host memory" in err
        assert "--wait SECONDS" in err

    def test_a_wait_launches_once_the_memory_frees(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        self._launch(vm, [self.FULL, self.FULL, None], wait_seconds=60)
        assert self.started == [vm]
        assert self.slept == [admission._MEMORY_POLL_SECONDS] * 2
        err = capsys.readouterr().err
        assert "waiting up to 60s" in err
        assert err.count("waiting up to") == 1

    def test_a_wait_records_why_it_held_the_vm(
        self,
        tmp_vmdir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A suite queue's create learns that host CPUs, not memory,
        held the VM, and for how long."""
        waits = tmp_path / "waits"
        monkeypatch.setenv(launch_waits.ENV, str(waits))
        cpu = iter([self.FULL, self.FULL, None])
        clock = [1000.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        vm = _make_vm(tmp_vmdir)
        with (
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.vm_launch.is_macos", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
            patch(
                "ltvm_pkg.admission._cpu_shortfall",
                side_effect=lambda *a: next(cpu),
            ),
            patch("ltvm_pkg.admission._share_shortfall", return_value=None),
            patch("ltvm_pkg.qemu_run._start_qemu"),
            patch(
                "ltvm_pkg.qemu_run.time.monotonic", side_effect=lambda: clock[0]
            ),
            patch("ltvm_pkg.qemu_run.time.sleep", side_effect=sleep),
            patch(
                "ltvm_pkg.launch_waits.time.time", side_effect=lambda: clock[0]
            ),
        ):
            vm_launch.launch_qemu(vm, wait_seconds=60)
        assert launch_waits.read(waits) == (
            {"cpu": 2 * admission._MEMORY_POLL_SECONDS},
            None,
        )

    def test_a_wait_gives_up_at_its_deadline(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            self._launch(
                _make_vm(tmp_vmdir),
                itertools.repeat(self.FULL),
                wait_seconds=12,
            )
        assert self.started == []
        # The last sleep is cut short so the give-up lands on the deadline.
        assert self.slept == [5, 5, 2]
        err = capsys.readouterr().err
        assert "gave up after waiting 12s" in err
        assert "--wait SECONDS" not in err

    def test_a_vm_no_idle_host_could_hold_is_not_waited_for(
        self, tmp_vmdir: Path
    ) -> None:
        hopeless = admission._Shortfall(
            "not enough host memory", fits_when_idle=False
        )
        with pytest.raises(SystemExit):
            self._launch(_make_vm(tmp_vmdir), [hopeless], wait_seconds=600)
        assert self.slept == []

    def test_the_check_holds_the_lock_the_wait_and_the_start_do_not(
        self, tmp_vmdir: Path
    ) -> None:
        events: list[tuple[str, bool]] = []
        held = [False]

        @contextmanager
        def lock() -> Iterator[None]:
            held[0] = True
            try:
                yield
            finally:
                held[0] = False

        answers = iter([self.FULL, None])

        def shortfall(_vm: VMInfo, **_kw: Any) -> Any:
            events.append(("check", held[0]))
            return next(answers)

        with (
            patch("ltvm_pkg.launch_hold._launch_lock", lock),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.vm_launch.is_macos", return_value=False),
            patch(
                "ltvm_pkg.admission._memory_shortfall", side_effect=shortfall
            ),
            patch(
                "ltvm_pkg.qemu_run._start_qemu",
                side_effect=lambda _vm, **_kw: events.append(
                    ("start", held[0])
                ),
            ),
            patch(
                "ltvm_pkg.qemu_run.time.sleep",
                side_effect=lambda _s: events.append(("sleep", held[0])),
            ),
        ):
            vm_launch.launch_qemu(_make_vm(tmp_vmdir), wait_seconds=60)
        assert events == [
            ("check", True),
            ("sleep", False),
            ("check", True),
            ("start", False),
        ]

    def test_the_launch_lock_is_two_files_in_the_vm_dir(
        self, tmp_vmdir: Path
    ) -> None:
        def refused(name: str, mode: int) -> bool:
            with open(tmp_vmdir / name) as other:
                try:
                    fcntl.flock(other, mode | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
            return False

        with launch_hold._launch_lock():
            assert refused(".admit.lock", fcntl.LOCK_EX)
            # What an older ltvm's launch asks for.
            assert refused(".launch.lock", fcntl.LOCK_EX)
            assert not refused(".launch.lock", fcntl.LOCK_SH)
        assert not refused(".admit.lock", fcntl.LOCK_EX)
        assert not refused(".launch.lock", fcntl.LOCK_EX)


class TestLaunchTogether:
    """A cluster fork's nodes are let through as one."""

    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.events: list[str] = []
        self.running: list[VMInfo] = []

        @contextmanager
        def lock() -> Iterator[None]:
            self.events.append("lock")
            yield
            self.events.append("unlock")

        def start(vm: VMInfo, **_kw: object) -> None:
            self.events.append(vm.name)

        monkeypatch.setattr(launch_hold, "_launch_lock", lock)
        monkeypatch.setattr(qemu_run, "_start_qemu", start)
        monkeypatch.setattr(qemu_run, "is_running", lambda vm: False)
        monkeypatch.setattr(admission, "is_macos", lambda: False)
        monkeypatch.setattr(vm_launch, "is_macos", lambda: False)
        monkeypatch.setattr(
            admission, "_running_vms", lambda skip="": self.running
        )
        monkeypatch.setattr(admission, "_cpu_shortfall", lambda *a: None)

    def _nodes(self, tmp_vmdir: Path, n: int = 2) -> list[VMInfo]:
        nodes = []
        for i in range(n):
            vm = replace(_make_vm(tmp_vmdir), name=f"cl1-n{i}", mem=1500)
            vm.fork_mb = 1000
            vm.overlay_path.touch()
            nodes.append(vm)
        return nodes

    def _budget(self, monkeypatch: pytest.MonkeyPatch, mb: int) -> None:
        budget = host_memory.MemoryBudget(mb, "MemTotal", 0, 1.0)
        monkeypatch.setattr(host_memory, "memory_budget", lambda *a: budget)

    def test_a_host_with_room_for_one_node_starts_none(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nodes = self._nodes(tmp_vmdir)
        self._budget(monkeypatch, 1500)
        with pytest.raises(SystemExit):
            vm_launch.launch_together(nodes, incoming=True)
        assert self.events == ["lock", "unlock"]

        self._budget(monkeypatch, 2000)
        vm_launch.launch_together(nodes, incoming=True)
        assert self.events[2:] == ["lock", "unlock", "cl1-n0", "cl1-n1"]

    def test_the_live_count_takes_every_node(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = []

        def admits(mems: list[int], *a: object, **kw: object) -> None:
            asked.append(mems)

        monkeypatch.setattr(admission, "live_admits", admits)
        self._budget(monkeypatch, 9000)
        vm_launch.launch_together(self._nodes(tmp_vmdir, 3), incoming=True)
        assert asked == [[1000, 1000, 1000]]

    def test_working_sets_are_read_before_the_lock(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fork = replace(_make_vm(tmp_vmdir), name="other", pid=77, fork_mb=600)
        self.running = [fork]
        self._budget(monkeypatch, 9000)
        monkeypatch.setattr(
            mem_packing, "pss_mb", lambda pid: self.events.append("pss") or 700
        )
        vm_launch.launch_together(self._nodes(tmp_vmdir), incoming=True)
        assert self.events == ["pss", "lock", "unlock", "cl1-n0", "cl1-n1"]
        assert admission.working_mb(fork) == 700

    def test_waits_are_split_by_reason(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = [100.0]

        @contextmanager
        def lock() -> Iterator[None]:
            clock[0] += 3
            yield

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        full = TestLaunchWaitsForMemory.FULL
        answers = iter([full, None])
        monkeypatch.setattr(launch_hold, "_launch_lock", lock)
        monkeypatch.setattr(
            admission, "_memory_shortfall", lambda *_vms, **_kw: next(answers)
        )
        fake = MagicMock(wraps=time, monotonic=lambda: clock[0], sleep=sleep)
        monkeypatch.setattr(admission, "time", fake)
        monkeypatch.setattr(host_wait, "time", fake)
        waits: dict[str, float] = {}
        vm_launch.launch_together(
            self._nodes(tmp_vmdir), wait_seconds=60, incoming=True, waits=waits
        )
        assert waits == {
            "launch_lock": 6.0,
            "memory": admission._MEMORY_POLL_SECONDS,
        }


# ── kill_qemu ────────────────────────────────────────────


class TestKillQemu:
    """kill_qemu sends SIGTERM, escalates to SIGKILL, cleans up TAP."""

    def test_no_pid_just_clears_tap(self, tmp_vmdir: Path) -> None:
        """pid=0 skips the signalling path but still tears down TAP."""
        vm = _make_vm(tmp_vmdir)
        vm.pid = 0
        run_calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            if isinstance(cmd, list):
                run_calls.append(cmd)
            r = MagicMock()
            r.returncode = 0
            return r

        kill_calls: list[int] = []

        def fake_kill(pid, sig):
            kill_calls.append(sig)

        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=fake_run),
            patch("ltvm_pkg.qemu_run.os.kill", side_effect=fake_kill),
            patch.object(VMInfo, "update_pid"),
        ):
            qemu_run.kill_qemu(vm)
        # No signals sent
        assert kill_calls == []
        # TAP teardown + ARP flush still happen
        assert any(
            len(c) >= 4 and c[1:4] == ["link", "del", vm.tap] for c in run_calls
        )
        assert any("neigh" in c for c in run_calls)

    def test_clean_sigterm_shutdown(self, tmp_vmdir: Path) -> None:
        """A process that exits after SIGTERM is not escalated to SIGKILL."""
        import signal as _signal

        vm = _make_vm(tmp_vmdir)
        vm.pid = 555
        sent: list[int] = []
        # The kill_qemu flow:
        #   1. is_running(): os.kill(pid, 0) succeeds + comm reads qemu
        #   2. os.kill(pid, SIGTERM)
        #   3. loop: os.kill(pid, 0) raises OSError -> process gone
        # We simulate this by tracking how many kill(0) calls we've seen
        # and only raising on the 2nd onward.
        zero_calls = [0]

        def fake_kill(pid, sig):
            sent.append(sig)
            if sig == 0:
                zero_calls[0] += 1
                if zero_calls[0] >= 2:
                    raise OSError("gone")

        with (
            patch("ltvm_pkg.qemu_run.run"),
            patch("ltvm_pkg.qemu_run.os.kill", side_effect=fake_kill),
            patch("ltvm_pkg.qemu_run.time.sleep"),
            # is_running() reads /proc/<pid>/comm; pretend the PID is qemu.
            patch("ltvm_pkg.processes.Path") as mock_path,
            patch.object(VMInfo, "update_pid") as mock_update,
        ):
            mock_path.return_value.read_text.return_value = "qemu-system-x86\n"
            qemu_run.kill_qemu(vm)
        assert _signal.SIGTERM in sent
        assert _signal.SIGKILL not in sent
        mock_update.assert_called_once_with(0)

    def test_sigkill_escalation(self, tmp_vmdir: Path) -> None:
        """A process that ignores SIGTERM gets SIGKILL after the grace period."""
        import signal as _signal

        vm = _make_vm(tmp_vmdir)
        vm.pid = 555
        sent: list[int] = []

        def fake_kill(pid, sig):
            sent.append(sig)
            # Alive through the SIGTERM grace period, gone after SIGKILL.
            if sig == 0 and _signal.SIGKILL in sent:
                raise ProcessLookupError

        with (
            patch("ltvm_pkg.qemu_run.run"),
            patch("ltvm_pkg.qemu_run.os.kill", side_effect=fake_kill),
            patch("ltvm_pkg.qemu_run.time.sleep"),
            patch("ltvm_pkg.processes.Path") as mock_path,
            patch.object(VMInfo, "update_pid") as mock_update,
        ):
            mock_path.return_value.read_text.return_value = "qemu-system-x86\n"
            qemu_run.kill_qemu(vm)
        assert _signal.SIGTERM in sent
        assert _signal.SIGKILL in sent
        mock_update.assert_called_once_with(0)

    def test_unsignalable_qemu_is_not_marked_stopped(
        self, tmp_vmdir: Path
    ) -> None:
        """A root QEMU whose `sudo kill` fails keeps its PID.

        Recording PID=0 for it hid a live guest from list, stop and
        destroy, and the next start failed on its locked pidfile.
        """
        vm = _make_vm(tmp_vmdir)
        vm.pid = 555
        refused = MagicMock(returncode=1)

        def fake_kill(pid, sig):
            if sig != 0:
                raise PermissionError

        with (
            patch("ltvm_pkg.qemu_run.run"),
            patch("ltvm_pkg.qemu_run.os.kill", side_effect=fake_kill),
            patch("ltvm_pkg.qemu_run.sudo_run", return_value=refused) as sudo,
            patch("ltvm_pkg.qemu_run.time.sleep"),
            patch("ltvm_pkg.qemu_run.is_running", return_value=True),
            patch.object(VMInfo, "update_pid") as mock_update,
            pytest.raises(SystemExit),
        ):
            qemu_run.kill_qemu(vm)
        mock_update.assert_not_called()
        assert [c.args[0][1] for c in sudo.mock_calls] == ["-15", "-9"]

    def _kill_blocked(
        self, tmp_vmdir: Path, exits_after: float
    ) -> tuple[MagicMock, float]:
        """kill_qemu of our own QEMU, which exits that long after SIGKILL."""
        vm = _make_vm(tmp_vmdir)
        vm.pid = 555
        clock = [0.0]
        killed: list[float] = []

        def fake_kill(pid: int, sig: int) -> None:
            if sig == signal.SIGKILL:
                killed.append(clock[0])
            if killed and clock[0] - killed[0] >= exits_after:
                raise ProcessLookupError

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        with (
            patch("ltvm_pkg.qemu_run.run"),
            patch("ltvm_pkg.qemu_run.os.kill", side_effect=fake_kill),
            patch("ltvm_pkg.qemu_run.time.sleep", side_effect=sleep),
            patch("ltvm_pkg.qemu_run.is_running", return_value=True),
            patch.object(VMInfo, "update_pid") as update,
        ):
            qemu_run.kill_qemu(vm)
        return update, clock[0] - killed[0]

    def test_waits_for_a_killed_qemu_blocked_on_disk(
        self, tmp_vmdir: Path
    ) -> None:
        """SIGKILL takes effect only when the I/O in progress ends."""
        update, waited = self._kill_blocked(tmp_vmdir, 30)
        update.assert_called_once_with(0)
        assert 30 <= waited < 31

    def test_killed_qemu_that_stays_is_not_called_another_users(
        self, tmp_vmdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            self._kill_blocked(tmp_vmdir, 1e6)
        err = capsys.readouterr().err
        assert "has not exited" in err
        assert "another user" not in err


class TestPidfileFallback:
    """A live QEMU recorded as PID=0 is found through its pidfile."""

    def test_live_qemu_in_pidfile_is_adopted(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid = 0
        vm.pid_path.write_text("51721\n")
        with patch(
            "ltvm_pkg.processes._qemu_pid_is", return_value=True
        ) as check:
            assert processes.is_running(vm)
        check.assert_called_once_with(51721, vm.name)
        assert vm.pid == 51721

    @pytest.mark.skipif(sys.platform != "linux", reason="/proc")
    def test_a_hidden_process_may_be_running(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As with a /proc mounted hidepid, where this user can only tell
        that there is a process."""
        vm = VMInfo("a", "", pid=os.getpid())
        recorded_as_stopped = VMInfo("b", "", pid=0)
        vm_state.SOCKETS.mkdir(exist_ok=True)
        recorded_as_stopped.pid_path.write_text(f"{os.getpid()}\n")
        gone = VMInfo("c", "", pid=2**22 + 1)
        for v in (vm, recorded_as_stopped, gone):
            assert not processes.may_be_running(v)
        monkeypatch.setattr(os, "access", lambda path, mode: False)
        assert processes.may_be_running(vm)
        assert processes.may_be_running(recorded_as_stopped)
        assert not processes.may_be_running(gone)

    def test_a_hidden_pidfile_may_be_a_running_one(
        self, tmp_vmdir: Path
    ) -> None:
        """QEMU makes it 0600."""
        vm = VMInfo("a", "", pid=0)
        assert not processes.may_be_running(vm)
        vm_state.SOCKETS.mkdir(exist_ok=True)
        vm.pid_path.touch(mode=0)
        assert processes.may_be_running(vm)

    def test_stale_pidfile_is_ignored(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid = 0
        vm.pid_path.write_text("51721\n")
        with patch("ltvm_pkg.processes._qemu_pid_is", return_value=False):
            assert not processes.is_running(vm)
        assert vm.pid == 0

    def test_no_pidfile(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid = 0
        with patch("ltvm_pkg.processes._qemu_pid_is") as check:
            assert not processes.is_running(vm)
        check.assert_not_called()

    def test_kill_qemu_tears_down_extra_taps(self, tmp_vmdir: Path) -> None:
        """kill_qemu must delete every TAP the VM owns, including extras.

        Without this the next ``ltvm create`` (or ``ltvm start``) on the
        same VM name would collide with the leftover TAPs.  The mgmt
        TAP always gets torn down; extras need explicit iteration.
        """
        vm = _make_vm(tmp_vmdir, name="co1-two")
        vm.pid = 0  # skip the signalling path; we only care about TAP teardown
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]

        run_calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            if isinstance(cmd, list):
                run_calls.append(cmd)
            r = MagicMock()
            r.returncode = 0
            return r

        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=fake_run),
            patch("ltvm_pkg.qemu_run.os.kill"),
            patch.object(VMInfo, "update_pid"),
        ):
            qemu_run.kill_qemu(vm)

        # Three TAPs should have been deleted: mgmt + 2 extras.
        deletions = {
            c[3]
            for c in run_calls
            if len(c) >= 4 and c[:3] == ["ip", "link", "del"]
        }
        # mgmt tap
        assert vm.tap in deletions
        # both extras
        for _idx, _type, _tap, _mac in vm.extra_nics():
            assert _tap in deletions

    def test_kill_qemu_skips_when_pid_is_not_qemu(
        self,
        tmp_vmdir: Path,
    ) -> None:
        """PID reuse: vm.pid points at a non-qemu process; we don't signal it."""
        import signal as _signal

        vm = _make_vm(tmp_vmdir)
        vm.pid = 555
        sent: list[int] = []

        def fake_kill(pid, sig):
            sent.append(sig)

        with (
            patch("ltvm_pkg.qemu_run.run"),
            patch("ltvm_pkg.qemu_run.os.kill", side_effect=fake_kill),
            patch("ltvm_pkg.processes.Path") as mock_path,
            patch.object(VMInfo, "update_pid") as mock_update,
        ):
            # Live PID but the comm is "bash" -- not our qemu.
            mock_path.return_value.read_text.return_value = "bash\n"
            qemu_run.kill_qemu(vm)
        # is_running's kill(0) probe gets recorded, but no SIGTERM/SIGKILL.
        assert _signal.SIGTERM not in sent
        assert _signal.SIGKILL not in sent
        # PID still gets reset to 0 because we want to clear stale state
        mock_update.assert_called_once_with(0)


# ── launch_qemu: QMP socket permissions ──────────────────


class TestLaunchQemuSocketPerms:
    """launch_qemu hands the QMP socket to the invoking user at 0o600.

    It must NOT be world-accessible: QMP exposes human-monitor-command
    and `migrate exec:`, both of which run a shell as the QEMU process
    owner (root for a VM created under sudo), and SOCKETS is 0755.
    """

    def test_socket_chmoded_to_0o600_after_launch(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.pid_path.write_text("12345\n")

        chmod_calls: list[tuple] = []

        def fake_chmod(path, mode, **_kw):
            chmod_calls.append((str(path), mode))

        h = _LaunchHarness()
        with (
            patch("ltvm_pkg.qemu_run.run", side_effect=h.run),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run",
                side_effect=h.subprocess_run,
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
            patch("ltvm_pkg.qemu_run.time.time", return_value=1700000000),
            patch.object(VMInfo, "update_pid"),
            patch.object(VMInfo, "update_last_boot"),
            patch("ltvm_pkg.qemu_run.os.chmod", side_effect=fake_chmod),
        ):
            vm_launch.launch_qemu(vm)

        socket_str = str(vm.socket_path)
        chmod_for_socket = [(p, m) for p, m in chmod_calls if p == socket_str]
        assert chmod_for_socket, (
            f"expected os.chmod({socket_str!r}, 0o600); got {chmod_calls}"
        )
        assert chmod_for_socket[0][1] == 0o600
        assert chmod_for_socket[0][1] & 0o077 == 0, (
            "QMP socket must not be group/world accessible"
        )


class TestIsRunningPidIdentity:
    """is_running must confirm the pid is *this* VM's qemu."""

    def _vm(self, name: str, pid: int = 42) -> VMInfo:
        return VMInfo(name=name, ip="1.2.3.4", pid=pid)

    def _patch_proc(self, comm: str, cmdline: bytes) -> Any:
        mock_path = MagicMock()
        mock_path.return_value.read_text.return_value = comm
        mock_path.return_value.read_bytes.return_value = cmdline
        return patch("ltvm_pkg.processes.Path", mock_path)

    def test_matching_name_is_running(self) -> None:
        with self._patch_proc(
            "qemu-system-x86\n",
            b"qemu-system-x86_64\x00-name\x00co1-single\x00-machine\x00microvm\x00",
        ):
            assert processes.is_running(self._vm("co1-single")) is True

    def test_other_vms_qemu_is_not_running(self) -> None:
        """The PID-reuse case that could SIGKILL the wrong VM.

        After a host reboot without `ltvm stop`, PIDs restart low and
        so do the stale pids in .info files, so VM A's stale pid can
        land on VM B's live qemu.  comm says "qemu-system" for both.
        """
        with self._patch_proc(
            "qemu-system-x86\n",
            b"qemu-system-x86_64\x00-name\x00co2-oss\x00-machine\x00microvm\x00",
        ):
            assert processes.is_running(self._vm("co1-single")) is False

    def test_unreadable_cmdline_keeps_prior_behavior(self) -> None:
        """Don't report a live VM as stopped just because /proc is coy."""
        mock_path = MagicMock()
        mock_path.return_value.read_text.return_value = "qemu-system-x86\n"
        mock_path.return_value.read_bytes.side_effect = PermissionError()
        with patch("ltvm_pkg.processes.Path", mock_path):
            assert processes.is_running(self._vm("co1-single")) is True

    def test_non_qemu_pid_reuse_still_rejected(self) -> None:
        with self._patch_proc("bash\n", b"bash\x00-c\x00sleep\x00"):
            assert processes.is_running(self._vm("co1-single")) is False


class TestLaunchElevation:
    """QEMU is launched as root; ltvm itself need not be.

    It writes its pidfile and QMP socket into /opt/qemu-vms/sockets,
    which is root-owned 0755 and which `doctor` asserts that mode on, so
    the launch elevates rather than the whole command.
    """

    def test_unprivileged_launch_goes_through_sudo(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        with patch("ltvm_pkg.qemu_run.os.geteuid", return_value=1000):
            _run_launch(vm, h)
        assert h.qemu_args is not None
        assert h.qemu_args[0] == "sudo"
        assert h.qemu_argv[0].endswith("qemu-system-x86_64")

    def test_root_launches_qemu_directly(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        h = _LaunchHarness()
        with patch("ltvm_pkg.qemu_run.os.geteuid", return_value=0):
            _run_launch(vm, h)
        assert h.qemu_args is not None
        assert h.qemu_args[0] != "sudo"


# ── an unprivileged guest's own scope ────────────────────


class TestGuestScope:
    """QEMU keeps its caller's cgroup; a guest must not die with its caller."""

    ENV = {"XDG_RUNTIME_DIR": "/run/user/1001"}
    MANAGER = "0::/user.slice/user-1001.slice/user@1001.service/app.slice/x"
    SESSION = "0::/user.slice/user-1001.slice/session-4.scope"

    @pytest.fixture(autouse=True)
    def _host(self, tmp_path: Path) -> None:
        self.host = tmp_path / "host"
        self.host.mkdir()

    def _scope(
        self,
        vm: VMInfo,
        env: dict[str, str],
        euid: int = 1001,
        cgroup: str = MANAGER,
        linger: bool = False,
    ) -> list[str]:
        proc = self.host / "cgroup"
        proc.write_text(f"{cgroup}\n")
        lingering = self.host / "linger"
        lingering.mkdir(exist_ok=True)
        if linger:
            (lingering / "alice").touch()
        with (
            patch("ltvm_pkg.qemu_scope._PROC_SELF_CGROUP", proc),
            patch("ltvm_pkg.qemu_scope._LINGER_DIR", lingering),
            patch(
                "ltvm_pkg.qemu_scope.pwd.getpwuid",
                return_value=MagicMock(pw_name="alice"),
            ),
            patch.dict("os.environ", env, clear=True),
            patch("ltvm_pkg.qemu_scope.os.geteuid", return_value=euid),
            patch("ltvm_pkg.qemu_scope.sys.platform", "linux"),
            patch(
                "ltvm_pkg.qemu_scope.shutil.which",
                return_value="/usr/bin/systemd-run",
            ),
            patch("ltvm_pkg.qemu_scope.time.time", return_value=1700000000),
        ):
            return qemu_scope._guest_scope(vm)

    def test_a_user_with_a_manager_gets_a_scope_per_guest(
        self, tmp_vmdir: Path
    ) -> None:
        prefix = self._scope(_make_vm(tmp_vmdir, name="co23-lnet"), self.ENV)
        assert prefix[:3] == ["systemd-run", "--user", "--scope"]
        [unit] = [a for a in prefix if a.startswith("--unit=")]
        assert re.fullmatch(
            r"--unit=ltvm-co23-lnet-1700000000-[0-9a-f]{8}\.scope", unit
        )
        assert "--collect" in prefix
        assert prefix[-1] == "--"

    def test_two_guests_of_one_name_in_one_second_get_their_own_units(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir, name="co23-lnet")
        units = [
            [a for a in self._scope(vm, self.ENV) if a.startswith("--unit=")]
            for _ in range(2)
        ]
        assert units[0] != units[1]

    def test_a_session_guest_without_linger_stays_in_its_session(
        self, tmp_vmdir: Path
    ) -> None:
        # user@UID.service stops at logout when linger is off; the session
        # scope does not, with KillUserProcesses=no.
        vm = _make_vm(tmp_vmdir)
        assert self._scope(vm, self.ENV, cgroup=self.SESSION) == []

    def test_a_caller_under_its_manager_gets_a_scope_without_linger(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        assert self._scope(vm, self.ENV, cgroup=self.MANAGER) != []
        other = "0::/user.slice/user-1002.slice/user@1002.service/x.scope"
        assert self._scope(vm, self.ENV, cgroup=other) == []

    def test_a_lingering_user_gets_a_scope_from_a_session(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        prefix = self._scope(vm, self.ENV, cgroup=self.SESSION, linger=True)
        assert prefix[:3] == ["systemd-run", "--user", "--scope"]

    def test_no_scope_without_a_user_manager_as_root_or_when_off(
        self, tmp_vmdir: Path
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        assert self._scope(vm, {}) == []
        assert self._scope(vm, self.ENV, euid=0) == []
        assert self._scope(vm, {**self.ENV, "LTVM_GUEST_SCOPE": "0"}) == []

    def _launch(
        self, tmp_vmdir: Path, results: list[int], refusal: str = ""
    ) -> list[list[str]]:
        vm = _make_vm(tmp_vmdir)
        vm.pid_path.write_text("12345\n")
        launched: list[list[str]] = []

        def subprocess_run(argv, **kwargs):
            launched.append(list(argv))
            if argv[0] == "systemd-run" and refusal:
                kwargs["stdout"].write(refusal + "\n")
                kwargs["stdout"].flush()
            r = MagicMock()
            r.returncode = results[len(launched) - 1]
            return r

        ready = MagicMock(
            ok=True, helper=Path("/usr/lib/qemu/qemu-bridge-helper")
        )
        with (
            patch(
                "ltvm_pkg.qemu_run.run", return_value=MagicMock(returncode=0)
            ),
            patch(
                "ltvm_pkg.qemu_run.subprocess.run", side_effect=subprocess_run
            ),
            patch("ltvm_pkg.qemu_run.is_running", return_value=False),
            patch("ltvm_pkg.admission._memory_shortfall", return_value=None),
            patch("ltvm_pkg.qemu_run.os.geteuid", return_value=1001),
            patch("ltvm_pkg.qemu_run.is_macos", return_value=False),
            patch("ltvm_pkg.vm_launch.is_macos", return_value=False),
            patch("ltvm_pkg.qemu_run.rootless.readiness", return_value=ready),
            patch(
                "ltvm_pkg.qemu_scope._guest_scope",
                return_value=["systemd-run", "--user", "--scope", "--"],
            ),
            patch.object(VMInfo, "update_pid"),
            patch.object(VMInfo, "update_last_boot"),
        ):
            vm_launch.launch_qemu(vm)
        return launched

    def test_an_unprivileged_guest_starts_in_its_scope(
        self, tmp_vmdir: Path
    ) -> None:
        [argv] = self._launch(tmp_vmdir, [0])
        assert argv[:4] == ["systemd-run", "--user", "--scope", "--"]
        assert "-daemonize" in argv

    def test_a_scope_systemd_refuses_falls_back_to_the_old_launch(
        self, tmp_vmdir: Path
    ) -> None:
        first, second = self._launch(
            tmp_vmdir,
            [1, 0],
            refusal="Failed to start transient scope unit: Access denied",
        )
        assert first[0] == "systemd-run"
        assert second[0] != "systemd-run" and "-daemonize" in second

    def test_a_qemu_that_fails_inside_its_scope_is_not_retried(
        self, tmp_vmdir: Path
    ) -> None:
        with pytest.raises(SystemExit):
            self._launch(tmp_vmdir, [1], refusal="")

    def test_a_qemu_socket_it_cannot_reach_is_not_a_refused_scope(
        self, tmp_vmdir: Path
    ) -> None:
        with pytest.raises(SystemExit):
            self._launch(
                tmp_vmdir,
                [1, 0],
                refusal="qemu-system-x86_64: -chardev socket,id=c0: "
                "Failed to connect to socket /tmp/x: Connection refused",
            )

    def test_a_user_bus_it_cannot_reach_falls_back_to_the_old_launch(
        self, tmp_vmdir: Path
    ) -> None:
        first, second = self._launch(
            tmp_vmdir,
            [1, 0],
            refusal="Failed to connect to bus: No medium found",
        )
        assert first[0] == "systemd-run"
        assert second[0] != "systemd-run"


class TestGuestCgroup:
    """_guest_cgroup names where a launched QEMU's memory is bounded."""

    MANAGER = "/user.slice/user-1000.slice/user@1000.service"

    @contextmanager
    def _own_scope(self) -> Iterator[None]:
        """A user whose guests get a scope, with the real _guest_scope."""
        with (
            patch("os.geteuid", return_value=1000),
            patch("ltvm_pkg.qemu_scope.sys.platform", "linux"),
            patch(
                "ltvm_pkg.qemu_scope.shutil.which",
                return_value="/usr/bin/systemd-run",
            ),
            patch(
                "ltvm_pkg.qemu_scope._manager_outlives_login", return_value=True
            ),
            patch.dict(
                "os.environ",
                {"XDG_RUNTIME_DIR": "/run/user/1000", "LTVM_GUEST_SCOPE": "1"},
            ),
            patch(
                "ltvm_pkg.rootless.readiness",
                return_value=MagicMock(ok=True),
            ),
        ):
            yield

    @pytest.mark.parametrize(
        ("name", "nested"),
        [
            (qemu_scope.GUEST_SLICE, "ltvm.slice/ltvm-guests.slice"),
            ("a-b-c.slice", "a.slice/a-b.slice/a-b-c.slice"),
            ("vms.slice", "vms.slice"),
        ],
    )
    def test_it_is_the_slice_the_scope_is_started_in(
        self, tmp_vmdir: Path, name: str, nested: str
    ) -> None:
        """systemd nests a slice under one for each dash in its name."""
        vm = _make_vm(tmp_vmdir)
        with (
            self._own_scope(),
            patch("ltvm_pkg.qemu_scope.GUEST_SLICE", name),
        ):
            assert f"--slice={name}" in qemu_scope._guest_scope(vm)
            assert qemu_scope._guest_cgroup(vm) == f"{self.MANAGER}/{nested}"

    def test_the_budget_reads_the_guests_slice(
        self, tmp_vmdir: Path, tmp_path: Path
    ) -> None:
        """A limit on the guests' slice bounds them; one on app.slice
        does not.  Before the first guest there is no such slice, and
        its parents' limits count."""
        root = tmp_path / "cgroup"
        manager = root / self.MANAGER.lstrip("/")
        (manager / "app.slice").mkdir(parents=True)
        (manager / "app.slice/memory.max").write_text(f"{4 << 30}\n")
        limit = host_memory._cgroup_memory_limit_mb

        def read(relative: str | None = None) -> int:
            return limit(root=root, relative=relative)

        vm = _make_vm(tmp_vmdir)
        with (
            self._own_scope(),
            patch("ltvm_pkg.host_memory._cgroup_memory_limit_mb", read),
            patch("ltvm_pkg.host_memory._read_meminfo_mb", return_value=65536),
        ):
            budget = host_memory.memory_budget(qemu_scope._guest_cgroup(vm))
            assert budget is not None and budget.total_mb == 65536
            (manager / "memory.max").write_text(f"{32 << 30}\n")
            budget = host_memory.memory_budget(qemu_scope._guest_cgroup(vm))
            assert budget is not None and budget.total_mb == 32768
            guests = manager / "ltvm.slice/ltvm-guests.slice"
            guests.mkdir(parents=True)
            (guests / "memory.max").write_text(f"{16 << 30}\n")
            budget = host_memory.memory_budget(qemu_scope._guest_cgroup(vm))
            assert budget is not None and budget.total_mb == 16384

    def test_no_scope_means_the_callers(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        with (
            patch("os.geteuid", return_value=1000),
            patch("ltvm_pkg.qemu_scope._guest_scope", return_value=[]),
        ):
            assert qemu_scope._guest_cgroup(vm) is None

    def test_root_qemu_stays_in_the_callers(self, tmp_vmdir: Path) -> None:
        vm = _make_vm(tmp_vmdir)
        with patch("os.geteuid", return_value=0):
            assert qemu_scope._guest_cgroup(vm) is None


_MACHINE_HELP = """Supported machines are:
pc-q35-noble         Ubuntu 24.04 PC (Q35 + ICH9, 2009)
ubuntu-q35           Ubuntu 24.04 PC (alias of pc-q35-noble)
q35                  Standard PC (Q35 + ICH9, 2009) (alias of pc-q35-9.2)
pc-q35-9.2           Standard PC (Q35 + ICH9, 2009)
pc-q35-10.0          Standard PC (Q35 + ICH9, 2009)
pc-q35-4.0.1         Standard PC (Q35 + ICH9, 2009) (deprecated)
pc-q35-2.12          Standard PC (Q35 + ICH9, 2009) (deprecated)
virt-10.1            QEMU 10.1 ARM Virtual Machine
"""


class TestRecordedMachine:
    """The versioned machine type create records, and what it changes."""

    # conftest stubs these; the tests here want the real ones.
    newest = staticmethod(qemu_run.newest_machine)
    types = staticmethod(qemu_run.machine_types.__wrapped__)

    def _types(self, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
        def run(cmd: list[str], **_kw: Any) -> Any:
            return subprocess.CompletedProcess(cmd, 0, text, "")

        with patch.object(qemu_run.subprocess, "run", run):
            got = self.types("qemu")
        monkeypatch.setattr(qemu_run, "machine_types", lambda _bin: got)

    @pytest.mark.parametrize(
        "text,arch,want",
        [
            (_MACHINE_HELP, "x86_64", "pc-q35-10.0"),
            (_MACHINE_HELP, "aarch64", "virt-10.1"),
            ("Supported machines are:\npc-q35-rhel9.6.0 RHEL\n", "x86_64", ""),
            ("", "x86_64", ""),
        ],
    )
    def test_newest(
        self, monkeypatch: pytest.MonkeyPatch, text: str, arch: str, want: str
    ) -> None:
        self._types(monkeypatch, text)
        assert self.newest(arch) == want

    def _args(self, vm: VMInfo, accel: str) -> list[str]:
        h = _LaunchHarness()
        with patch.object(vm_state, "accel_for", return_value=accel):
            _run_launch(vm, h)
        return h.qemu_args

    def test_an_older_vm_keeps_its_command_line(self, tmp_vmdir: Path) -> None:
        args = self._args(_make_vm(tmp_vmdir), "kvm")
        assert args[args.index("-machine") + 1].startswith("q35,accel=kvm")
        assert "hpet" not in " ".join(args)
        assert "romfile" not in " ".join(args)

    def test_a_recorded_type(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._types(monkeypatch, _MACHINE_HELP)
        vm = _make_vm(tmp_vmdir)
        vm.machine = "pc-q35-9.2"
        args = self._args(vm, "kvm")
        machine = args[args.index("-machine") + 1]
        assert machine.startswith("pc-q35-9.2,accel=kvm,hpet=off")
        nics = [a for a in args if a.startswith("virtio-net-pci,")]
        assert nics and all(",romfile=" in a for a in nics)

    def test_aarch64_has_no_hpet(self) -> None:
        vm = VMInfo(name="a", ip="", arch="aarch64", machine="virt-10.1")
        with patch.object(
            qemu_run,
            "qemu_machine_for_arch",
            return_value="virt,accel=hvf,gic-version=max",
        ):
            assert (
                qemu_run.machine_for(vm)
                == "virt-10.1,accel=hvf,gic-version=max"
            )

    def test_a_type_this_qemu_lacks(
        self,
        tmp_vmdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._types(monkeypatch, _MACHINE_HELP)
        monkeypatch.setattr(qemu_run, "newest_machine", self.newest)
        vm = _make_vm(tmp_vmdir)
        vm.machine = "pc-q35-11.2"
        vm.save()
        qemu_run._settle_machine(vm, "qemu")
        assert VMInfo.load(vm.name).machine == vm.machine == "pc-q35-10.0"
        assert "no longer restore" in capsys.readouterr().err
