"""Single-VM CLI commands (lifecycle, execution, diagnostics)."""

from __future__ import annotations

import argparse
import getpass
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager, redirect_stdout, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn

from . import (
    admission,
    bridge_addresses,
    fork_net,
    guest_reclaim,
    host_dump,
    host_memory,
    kernel_store,
    mem_packing,
    numa_dist,
    p2pmem,
    page_reporting,
    power_api,
    remote_host,
    rootless,
    shmrdma,
    shmrdma_req,
    vm_claim,
    vm_power,
    whpx,
    whpx_create,
    whpx_report,
)
from .admission import _clusters, keep_room, room_for
from .deploy import (
    UNMOUNT_CLIENTS,
    configure_single_lnet,
    configure_test_disks,
    premount_cleanup_script,
    uses_own_lnet,
)
from .host_setup import is_macos
from .lustre_build import elf_build_id
from .nic_guest import wait_for_layout as guest_nic_layout
from .nic_spec import DEFAULT_SPEED, NicSpec, NicSpecError, parse_speed
from .nic_spec import numa_problem as nic_numa_problem
from .paths import format_bytes, load_meta_safe
from .priv import SudoUnavailable, chmod_regular, sudo_prime, sudo_run
from .qemu_run import (
    die,
    host_node_problem,
    hvf_el2_supported,
    is_running,
    kill_qemu,
    newest_machine,
    numa_problem,
    qemu_supports_hvf_vgic,
    run,
)
from .qmp import qmp_execute
from .vm_launch import launch_qemu
from .vm_net import (
    GUEST_HOSTS_DEFAULT_SCRIPT,
    HOSTS_FILE,
    _ip_alloc_lock,
    _real_user_ssh_dir,
    alloc_ip,
    alloc_vm_addresses,
    check_tap_collision,
    mac_for_name,
    nic_network_problem,
    provision_vm_ssh,
    register_ssh_name,
    run_ssh,
    sets_console_level,
    ssh_client_config_error,
    ssh_never_connected,
    sshpass_scp_argv,
    tap_for_name,
    taps_for_vm,
    unregister_ssh_name,
    wait_for_ssh,
)
from .vm_options import VMOptions
from .vm_owner import resolve_owner_id
from .vm_state import (
    DEFAULT_TARGET,
    DISK_CACHE_MODES,
    DISK_PREALLOC_MODES,
    DISK_SIZE_BYTES,
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_TIMEOUT,
    EXIT_UNREACHABLE,
    MARKER,
    OVERLAYS,
    QEMU_IMG,
    ROOT_SIZE_BYTES,
    SOCKETS,
    SSH_TIMEOUT,
    SUBNET,
    VM_DIR,
    ClusterInfo,
    ClusterNotFound,
    CommandError,
    VMInfo,
    VMNotFound,
    default_disk_cache,
    lustre_libdir,
    nic_ip6,
    qemu_binary_for_arch,
    resolve_os_artifacts,
)


def check_layout(vm: VMInfo) -> None:
    """Report a requested guest-layout failure once at the CLI boundary."""
    try:
        guest_nic_layout(vm)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        # Creation's existing rollback removes only the failed new VM.
        die(str(exc))


def _os_family_for_vm(vm: VMInfo, context: str = "") -> str:
    """Resolve the OS family (e.g. 'rhel', 'debian') from ``vm.os_id``.

    Falls back to 'rhel' with a warning only when the target config is
    genuinely missing/broken (ValueError: unknown target / bad schema,
    FileNotFoundError: targets.yaml gone).  ``context`` is a short
    phrase appended to the warning message (e.g. 'kdump path').
    """
    if not vm.os_id:
        return "rhel"
    try:
        from .target_config import TargetConfig

        return TargetConfig(vm.os_id).os_family
    except (ValueError, FileNotFoundError) as e:
        suffix = f" {context}" if context else ""
        print(
            f"warning: cannot resolve target {vm.os_id!r}, "
            f"defaulting to rhel{suffix}: {e}",
            file=sys.stderr,
        )
        return "rhel"


# _seed_kdump_boot's ssh steps: the probe, an initramfs rebuild when the
# image lacks one, and the kdump restart.  cluster create budgets a
# node's create on their sum.
KDUMP_PROBE_TIMEOUT = 30
KDUMP_REGEN_TIMEOUT = 600
KDUMP_RELOAD_TIMEOUT = 300
KDUMP_SEED_BUDGET = (
    KDUMP_PROBE_TIMEOUT + KDUMP_REGEN_TIMEOUT + KDUMP_RELOAD_TIMEOUT
)


NMI_SYSCTL_CONF = "/etc/sysctl.d/90-ltvm-nmi.conf"
_NMI_SYSCTLS = (
    "kernel.panic_on_unrecovered_nmi",
    "kernel.panic_on_io_nmi",
    "kernel.unknown_nmi_panic",
)


def _nmi_panic_script(vm: VMInfo) -> str:
    """Shell that makes an NMI from the host panic the guest, now and
    every boot, or "" where NMIs do not apply.

    The boot cmdline does it on kernels from 5.8 (qemu_run.NMI_PANIC_ARGS);
    this drop-in does it on rocky8's 4.18, for every boot after this one.
    Best effort, like the rest of the kdump setup: _seed_kdump_boot runs
    it in the same ssh as its probe and ignores its status.
    """
    if vm.arch not in ("", "x86_64"):
        return ""
    body = "".join(f"{k} = 1\\n" for k in _NMI_SYSCTLS)
    return (
        f"printf '{body}' > {NMI_SYSCTL_CONF} && sysctl -q -p {NMI_SYSCTL_CONF}"
    )


CONSOLE_SYSCTL_CONF = "/etc/sysctl.d/90-ltvm-console.conf"


def _console_level_script(vm: VMInfo) -> str:
    """Shell that undoes the boot's `quiet` (see qemu_run's boot_args):
    the console level goes back to the kernel's built-in default, the
    fourth field of kernel.printk, now and, through a sysctl drop-in
    that systemd-sysctl applies early in userspace, on every later boot.
    So only the kernel's own boot messages stay off the console.

    When the user's --kernel-args choose a level, theirs stands: the
    drop-in is removed instead.  Best effort, like _nmi_panic_script.
    """
    if sets_console_level(vm.kernel_args):
        return f"rm -f {CONSOLE_SYSCTL_CONF}"
    return (
        "set -- $(cat /proc/sys/kernel/printk) && "
        "printf 'kernel.printk = %s %s %s %s\\n' $4 $2 $3 $4 "
        f"> {CONSOLE_SYSCTL_CONF} && sysctl -q -p {CONSOLE_SYSCTL_CONF}"
    )


IO_URING_SYSCTL_CONF = "/etc/sysctl.d/90-ltvm-io-uring.conf"
_IO_URING_SYSCTL = "/proc/sys/kernel/io_uring_disabled"


def _io_uring_script() -> str:
    """Shell that turns io_uring on, now and every boot, where the
    kernel has kernel.io_uring_disabled (6.6 and the EL9 and EL10
    backports).  The EL kernels default it to 2, off for everyone, in
    the source with no config option, and sanity test_906 then fails
    in fio with EPERM.  A kernel without the sysctl is left alone.
    Best effort, like _nmi_panic_script.
    """
    return (
        f"if [ -e {_IO_URING_SYSCTL} ]; then "
        f"printf 'kernel.io_uring_disabled = 0\\n' > {IO_URING_SYSCTL_CONF} "
        f"&& sysctl -q -p {IO_URING_SYSCTL_CONF}; fi"
    )


JOURNALD_CONSOLE_CONF = "/run/systemd/journald.conf.d/90-ltvm-console.conf"


def _journald_console_script() -> str:
    """Shell that keeps journald's info messages off the serial console
    from now until the guest reboots.

    The boot's forward_to_console shows a boot's progress, which
    wait_for_ssh watches for, but after it every ssh login put about
    800 bytes on the console, and each byte costs the host a VM exit.
    Notice and above still go there.  The drop-in is under /run so the
    next boot shows its progress again; ltvm-power applies it again
    after a power cycle.  `systemd.journald.max_level_console=` in
    --kernel-args overrides it.  Best effort, like _nmi_panic_script.
    """
    return (
        f"mkdir -p {os.path.dirname(JOURNALD_CONSOLE_CONF)} && "
        "printf '[Journal]\\nMaxLevelConsole=notice\\n' "
        f"> {JOURNALD_CONSOLE_CONF} && systemctl --no-block restart systemd-journald"
    )


# How long a crash trigger waits for the crash kernel to load.  A VM
# just created or started loads it in the background (see
# _seed_kdump_boot), which a nested or loaded host can stretch to a
# minute or more on its first boot.
CRASH_KERNEL_WAIT = 180


def _wait_crash_kernel(vm: VMInfo) -> None:
    """Wait until the guest has a crash kernel loaded, so a crash fired
    now leaves a vmcore.  Immediate when it is already loaded; a note on
    stderr, never a failure, when it is not or the guest cannot say.

    A guest the host dumps needs its watcher instead, which runs from
    the start; a warning when it does not."""
    if host_dump.booted_with(vm):
        if host_dump.watcher_pid(vm.name) is None:
            print(
                f"warning: no crash dump watcher runs for '{vm.name}', so "
                f"the crash will not leave a vmcore (`ltvm stop "
                f"{vm.name} && ltvm start {vm.name}` starts one)",
                file=sys.stderr,
            )
        return
    script = (
        f"for i in $(seq {CRASH_KERNEL_WAIT}); do "
        '[ "$(cat /sys/kernel/kexec_crash_loaded 2>/dev/null)" = 1 ] '
        "&& exit 0; sleep 1; done; exit 1"
    )
    try:
        r = run_ssh(vm.ssh_host, script, timeout=CRASH_KERNEL_WAIT + 30)
    except Exception as e:  # noqa: BLE001 - the guest may be hung
        print(
            f"note: could not check '{vm.name}' for a loaded crash kernel: {e}",
            file=sys.stderr,
        )
        return
    if r.returncode != 0:
        print(
            f"warning: '{vm.name}' has no crash kernel loaded after "
            f"{CRASH_KERNEL_WAIT}s; the crash will not leave a vmcore "
            f"(check `systemctl status kdump` in the guest)",
            file=sys.stderr,
        )


# rc.local may still be binding the devices when ssh first answers
SHMRDMA_NIC_PROBE = (
    "for i in 1 2 3 4 5 6 7 8 9 10; do "
    "out=$(rdma link show 2>/dev/null) || {{ echo no-rdma-tool; exit 0; }}; "
    "ok=1; for n in {nics}; do "
    'echo "$out" | grep -qw "netdev $n" || ok=0; done; '
    '[ $ok = 1 ] && break; sleep 1; done; echo "$out"'
)


def _check_shmrdma_nics(vm: VMInfo) -> None:
    """Warn when a --nic shmrdma NIC booted with no RDMA device on it.

    An image whose shmrdma driver predates these NICs passes preflight
    (it has the module) but binds nothing to them.  Best effort, like
    _check_nic_numa.
    """
    nics = [
        f"eth{idx}"
        for idx, nic, _tap, _mac in vm.extra_nics()
        if nic.type == "shmrdma"
    ]
    if not nics:
        return
    try:
        r = run_ssh(
            vm.ssh_host,
            SHMRDMA_NIC_PROBE.format(nics=" ".join(nics)),
            timeout=KDUMP_PROBE_TIMEOUT + 15,
        )
    except Exception as e:  # noqa: BLE001 - best-effort check
        print(
            f"warning: could not check shmrdma NICs on '{vm.name}': {e}",
            file=sys.stderr,
        )
        return
    if "no-rdma-tool" in r.stdout:
        return
    bound = set(re.findall(r"\bnetdev (\S+)", r.stdout))
    missing = [n for n in nics if n not in bound]
    if missing:
        print(
            f"warning: {vm.name}: no RDMA device on {', '.join(missing)}.  "
            f"An image built before --nic shmrdma has a driver that does "
            f"not bind to these NICs; rebuild it with `ltvm build image`.",
            file=sys.stderr,
        )


def _check_p2pmem(vm: VMInfo) -> None:
    """Warn when a --p2pmem VM booted with no published P2P memory.

    An image that predates --p2pmem has no driver for the device.  Best
    effort, like _check_shmrdma_nics.
    """
    if not vm.p2pmem:
        return
    try:
        r = run_ssh(
            vm.ssh_host, p2pmem.GUEST_CHECK, timeout=KDUMP_PROBE_TIMEOUT + 15
        )
    except Exception as e:  # noqa: BLE001 - best-effort check
        print(
            f"warning: could not check P2P memory on '{vm.name}': {e}",
            file=sys.stderr,
        )
        return
    if not any(ln.split()[1:2] == ["1"] for ln in r.stdout.splitlines()):
        print(
            f"warning: {vm.name}: no published P2P memory "
            f"(--p2pmem {vm.p2pmem}).  Its image may predate --p2pmem; "
            f"rebuild it with `ltvm build image`, and see dmesg for "
            f"ltvm_p2pmem.",
            file=sys.stderr,
        )


def _check_nic_numa(vm: VMInfo) -> None:
    """Warn when a NIC booted without the NUMA node its --nic asked for.

    The guest's rc.local sets the node (fc_nic_numa=), and an image built
    before that ignores the parameter, so the NIC stays on no node with
    nothing else to show for it.  Best effort, like _seed_kdump_boot.
    """
    wanted = {
        idx: nic.node
        for idx, nic, _tap, _mac in vm.extra_nics()
        if nic.node is not None
    }
    if not wanted:
        return
    probe = "; ".join(
        f"echo eth{idx} $(cat /sys/class/net/eth{idx}/device/../numa_node "
        f"2>/dev/null || echo missing)"
        for idx in wanted
    )
    try:
        r = run_ssh(vm.ssh_host, probe, timeout=KDUMP_PROBE_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - best-effort check
        print(
            f"warning: could not check NIC NUMA nodes on '{vm.name}': {e}",
            file=sys.stderr,
        )
        return
    got = dict(
        line.split(None, 1) for line in r.stdout.splitlines() if " " in line
    )
    wrong = [
        f"eth{idx}: node {got.get(f'eth{idx}', 'unknown')}, wanted {node}"
        for idx, node in wanted.items()
        if got.get(f"eth{idx}", "").strip() != str(node)
    ]
    if wrong:
        print(
            f"warning: {vm.name}: NIC NUMA nodes not applied "
            f"({'; '.join(wrong)}).  An image built before fc_nic_numa "
            f"ignores --nic node=; rebuild it with `ltvm build image`.",
            file=sys.stderr,
        )


def _seed_kdump_boot(vm: VMInfo) -> None:
    """Ensure /boot has vmlinuz + kdump initramfs for kexec-on-panic.

    QEMU passes the kernel externally via -kernel, so the VM image has
    no /boot/vmlinuz or initramfs unless image_build baked them in.
    Fresh images ship with both pre-built, so this is one ssh: the
    probe, which also queues the kdump service without waiting for it.

    Not waiting is the point.  The service is enabled in the image and
    already starting when ssh first answers, and on RHEL its first run
    builds the kdump initramfs with dracut (seconds on an idle host,
    much longer nested or under load).  A synchronous restart here
    killed that run, started it over and held create, start and every
    cluster node until it finished.  The crash kernel finishes loading
    in the background; `vm nmi` and `crash-collect --trigger` wait for
    it (_wait_crash_kernel) before they fire.
    """
    if not vm.kernel:
        return
    setup = "".join(
        f"{{ {step}; }} >/dev/null 2>&1; "
        for step in (
            _nmi_panic_script(vm),
            _console_level_script(vm),
            _io_uring_script(),
            _journald_console_script(),
            GUEST_HOSTS_DEFAULT_SCRIPT,
        )
        if step
    )
    if host_dump.booted_with(vm):
        # The host takes the dump: no kdump to start.
        if setup:
            try:
                run_ssh(
                    vm.ssh_host, setup + "true", timeout=KDUMP_PROBE_TIMEOUT
                )
            except Exception as e:  # noqa: BLE001 - best-effort step
                print(
                    f"warning: could not set up '{vm.name}' for crash "
                    f"dumps: {e}",
                    file=sys.stderr,
                )
        return

    if not vm.kver:
        raise RuntimeError(
            f"VM {vm.name!r} has no kver recorded; recreate the VM"
        )
    kver = vm.kver

    # Determine OS family from target config.  A blanket
    # `except Exception: pass` would silently fall back to "rhel" for
    # a Debian VM, so _os_family_for_vm() narrows to the missing/broken
    # target cases.
    os_family = _os_family_for_vm(vm, "kdump path")

    if os_family == "debian":
        initrd_path = f"/var/lib/kdump/initrd.img-{kver}"
        service = "kdump-tools"
        reload_cmd = (
            "kdump-config load 2>&1; systemctl restart kdump-tools 2>&1"
        )
    elif os_family == "suse":
        initrd_path = "/var/lib/kdump/initrd"
        service = "kdump"
        reload_cmd = "systemctl restart kdump 2>&1"
    else:
        initrd_path = f"/boot/initramfs-{kver}.img"
        service = "kdump"
        reload_cmd = "systemctl restart kdump 2>&1"

    # Every ssh step below is best-effort for the same reason the
    # reload at the end of this function is (see its comment): kdump is
    # a debugging convenience, and on a TCG guest or a loaded host any
    # of these can exceed its timeout.  An unguarded TimeoutExpired
    # propagated through _launch_and_wait into cmd_create's `except
    # BaseException`, which destroyed a VM that had booted fine and
    # exited with a traceback.
    try:
        # `start` is a no-op for a service already active or starting,
        # so the boot's own run carries on; one that failed is retried.
        # --no-block returns once the job is queued.
        probe = run_ssh(
            vm.ssh_host,
            f"test -f /boot/vmlinuz-{kver} && test -f {initrd_path}; "
            "rc=$?; "
            + setup
            + f"[ $rc = 0 ] && systemctl --no-block start {service} "
            ">/dev/null 2>&1; exit $rc",
            timeout=KDUMP_PROBE_TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001 - best-effort step
        print(
            f"warning: could not probe kdump files on '{vm.name}': {e} -- "
            f"skipping kdump setup",
            file=sys.stderr,
        )
        return
    if probe.returncode == 0:
        return
    # Image predates baked-in kdump artifacts (or they got wiped).
    # Fall back to seeding from the host's kernel dir: scp vmlinuz
    # to /boot/, then regenerate initramfs inside the VM so it has
    # matching module dependencies for the kernel actually running.
    # The VM's own kernel file, not the kernel dir's current one, which a
    # rebuild may have replaced since the VM was created (kernel_store).
    kernel_dir = Path(vm.kernel).parent if vm.kernel else None
    vmlinuz = kernel_dir / "vmlinuz" if kernel_dir else None
    if vm.kernel and kernel_store.is_versioned_name(Path(vm.kernel).name):
        vmlinuz = Path(vm.kernel)
    if not vmlinuz or not vmlinuz.exists():
        die(
            f"no vmlinuz next to {vm.kernel!r} to seed to VM; "
            f"rebuild the image with `ltvm build image` "
            f"or restore the kernel output dir."
        )
    scp_r = run(
        sshpass_scp_argv(
            str(vmlinuz),
            f"root@{vm.ssh_host}:/boot/vmlinuz-{kver}",
            extra_opts=["-o", "ConnectTimeout=5"],
        ),
    )
    if scp_r.returncode != 0:
        err = (scp_r.stderr or scp_r.stdout or "").strip()
        die(
            f"failed to seed vmlinuz to '{vm.name}' "
            f"(rc={scp_r.returncode}): {err}"
        )
    if os_family == "debian":
        regen_cmd = f"update-initramfs -c -k {kver}"
    elif os_family == "suse":
        # kdump.service runs mkdumprd itself when the initrd is
        # missing, and restarting it waits out a first-boot run
        # rather than racing it.
        regen_cmd = (
            f"ln -sf vmlinuz-{kver} /boot/vmlinuz && systemctl restart kdump"
        )
    else:
        regen_cmd = f"dracut --kver {kver} --force {initrd_path}"
    # 600s, not 120: dracut on a TCG guest is in the same league as
    # the kdump restart below, which was raised to 300 for exactly
    # this reason.  And the return code is checked -- it used to be
    # discarded entirely, so a failed regen left /boot/vmlinuz-<k>
    # with no initramfs and `vm crash-collect` later reported "no
    # vmcore found" with nothing pointing at the cause.
    try:
        regen = run_ssh(vm.ssh_host, regen_cmd, timeout=KDUMP_REGEN_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - best-effort step
        print(
            f"warning: initramfs regen on '{vm.name}' did not "
            f"complete: {e} -- kdump will not produce a vmcore",
            file=sys.stderr,
        )
        return
    if regen.returncode != 0:
        err = (regen.stderr or regen.stdout or "").strip().splitlines()
        print(
            f"warning: initramfs regen on '{vm.name}' failed "
            f"(rc={regen.returncode}): {err[-1] if err else 'no output'}"
            f" -- kdump will not produce a vmcore",
            file=sys.stderr,
        )
        return
    # The files were just seeded, so the service has to run again to
    # load them, and here it is waited for: this path is rare.
    #
    # kdump seeding is a debugging convenience, not required for the VM to
    # function.  Under TCG emulation -- a cross-arch guest, or any guest
    # started with LTVM_FORCE_TCG -- a kdump restart routinely exceeds 30s,
    # which aborted `ltvm create` outright.  Allow more time and treat a
    # slow or failed reload as non-fatal.
    try:
        run_ssh(vm.ssh_host, reload_cmd, timeout=KDUMP_RELOAD_TIMEOUT)
    except Exception as e:  # noqa: BLE001 - best-effort step
        print(f"warning: kdump reload on '{vm.name}' did not complete: {e}")


def _ago(epoch: int) -> str:
    """Format epoch as relative time (e.g. '2h ago', '3d ago'), or '-'."""
    if not epoch:
        return "-"
    delta = int(time.time()) - epoch
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


_SIZE_SUFFIXES = {"M": 1 << 20, "G": 1 << 30}
_MIN_DISK_BYTES = 64 * (1 << 20)  # 64 MiB
_MIN_ROOT_BYTES = 1 << 30  # 1 GiB
_MAX_DISK_BYTES = 100 * (1 << 30)  # 100 GiB


def _size_label(nbytes: int) -> str:
    """A size as the user would have typed it: 8G, 512M."""
    if nbytes % (1 << 30) == 0:
        return f"{nbytes // (1 << 30)}G"
    return f"{nbytes // (1 << 20)}M"


def _parse_size(
    value: str | int | None,
    *,
    default: int,
    flag: str,
    minimum: int,
    min_label: str,
) -> int:
    """Parse a disk size to bytes.

    Accepts:
      * None or "" -> default
      * str like "500M", "10G" (suffix required, M or G)
      * int bytes -- validated against the same floor/ceiling as the
        string path.  A below-floor or above-ceiling int raises
        SystemExit, matching the string behavior; no silent substitution
        of the default (which previously surprised callers passing a
        small-but-deliberate byte count).

    Raises SystemExit on out-of-range or invalid input.
    """
    if value is None or value == "":
        return default
    if isinstance(value, int):
        if value < minimum:
            die(f"disk size {value} bytes is below the minimum of {min_label}")
        if value > _MAX_DISK_BYTES:
            die(f"disk size {value} bytes exceeds the maximum of 100G")
        return value
    s = value.strip().upper()
    if not s:
        return default
    suffix = s[-1]
    if suffix not in _SIZE_SUFFIXES:
        die(f"Invalid {flag} '{value}': suffix must be M or G (e.g. 500M, 2G)")
    try:
        n = int(s[:-1])
    except ValueError:
        die(f"Invalid {flag} '{value}': not a number before the suffix")
    if n <= 0:
        die(f"Invalid {flag} '{value}': size must be positive")
    result = n * _SIZE_SUFFIXES[suffix]
    if result < minimum:
        die(f"{flag} '{value}' is below the minimum of {min_label}")
    if result > _MAX_DISK_BYTES:
        die(f"{flag} '{value}' exceeds the maximum of 100G")
    return result


def _parse_disk_size(value: str | int | None) -> int:
    """Parse an MDT/OST disk size (``--disk-size``) to bytes."""
    return _parse_size(
        value,
        default=DISK_SIZE_BYTES,
        flag="--disk-size",
        minimum=_MIN_DISK_BYTES,
        min_label="64M",
    )


def parse_nvme_size(value: str, flag: str = "--nvme") -> int:
    size = _parse_size(
        value,
        default=0,
        flag=flag,
        minimum=_MIN_DISK_BYTES,
        min_label="64M",
    )
    if not size:
        die(f"{flag} requires a size with suffix M or G (e.g. 2G)")
    return size


def nvme_summary(sizes: list[int]) -> str:
    return "+".join(
        f"{count}x{_size_label(size)}" for size, count in Counter(sizes).items()
    )


def _parse_root_size(value: str | int | None) -> int:
    """Parse the root (OS) disk size (``--root-size``) to bytes.

    The floor is coarse; what a root disk actually has to clear is the
    base image it overlays, which _check_root_size_fits knows once the
    image is resolved.
    """
    return _parse_size(
        value,
        default=ROOT_SIZE_BYTES,
        flag="--root-size",
        minimum=_MIN_ROOT_BYTES,
        min_label="1G",
    )


def _check_root_size_fits(root_size: int, image: str) -> None:
    """Refuse a root disk smaller than the image it overlays.

    qemu-img would take the resize and the VM would then read past the
    end of its own filesystem.
    """
    try:
        base_bytes = Path(image).stat().st_size
    except OSError:
        return
    if root_size < base_bytes:
        die(
            f"--root-size {root_size // (1 << 20)}M is smaller than the "
            f"base image it overlays ({base_bytes // (1 << 20)}M): "
            f"{image}"
        )


# ── lifecycle ────────────────────────────────────────────


_VM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def parse_nics(raw_nics: list[str]) -> list[NicSpec]:
    """Parse every ``--nic`` value, or die naming the first bad one.

    Syntax only (``nic_spec.NicSpec.parse``); whether a passthrough
    device exists is checked in ``_validate_create_bounds``.
    """
    try:
        return [NicSpec.parse(raw) for raw in raw_nics]
    except NicSpecError as e:
        die(str(e))


def _validate_vm_name(name: str) -> None:
    """Reject VM names with characters that break /etc/hosts, SSH
    config, hostnames, shell quoting, or QEMU's fc_name= cmdline arg.

    Allowed: ASCII alnum, dot, underscore, hyphen.  Must start with
    alnum (no leading hyphen so it doesn't look like a CLI flag).
    """
    if not name:
        die("VM name is empty")
    if len(name) > 63:
        # /etc/hosts hostname limit + DNS label limit
        die(f"VM name too long ({len(name)} > 63): {name!r}")
    if not _VM_NAME_RE.match(name):
        die(
            f"invalid VM name {name!r}: only ASCII letters, digits, "
            f"'.', '_', '-' are allowed (must start with alnum)"
        )


_VM_NAME_UNSAFE = set("*?[]!/\\")


def _validate_vm_name_for_lookup(name: str) -> None:
    """Reject names that are unsafe to interpolate into a path or glob.

    Deliberately weaker than ``_validate_vm_name``: commands that act
    on an *existing* VM must stay able to address one created before
    the create-time charset rules existed.  What they must not do is
    accept a pattern as a name. A path separator would let an artifact
    lookup escape the VM directory.
    """
    if not name:
        die("VM name is empty")
    bad = sorted(_VM_NAME_UNSAFE & set(name))
    if bad:
        die(
            f"invalid VM name {name!r}: {''.join(bad)!r} not allowed "
            f"(names are not patterns -- pass each VM name in full)"
        )
    if name == ".." or name.startswith("../") or name in (".", ""):
        die(f"invalid VM name {name!r}")


KERNEL_ARGS_MAX = 1024

# Boot parameters ltvm sets and depends on: root= and console= make the
# VM boot and log, and rc.local configures the guest from fc_*.
_RESERVED_KERNEL_ARGS = ("root", "console")


def _validate_kernel_args(raw: str | None) -> str:
    """Check --kernel-args and return it stripped ("" when not given)."""
    if not raw:
        return ""
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        die("--kernel-args must be one line of printable characters")
    args = raw.strip()
    if len(args) > KERNEL_ARGS_MAX:
        die(
            f"--kernel-args is {len(args)} characters; the limit is "
            f"{KERNEL_ARGS_MAX}, which keeps the whole command line "
            f"inside the kernel's 2048 bytes"
        )
    for word in args.split():
        key = word.split("=", 1)[0]
        if key in _RESERVED_KERNEL_ARGS or key.startswith("fc_"):
            die(
                f"--kernel-args may not set {key}=: ltvm sets it, and "
                f"the VM depends on ltvm's value"
            )
    return args


# create flags fixed at create time: the overlay, data disks and QEMU
# cmdline are all built from them.
_RESOURCE_FLAGS = {
    "vcpus": "--vcpus",
    "mem": "--mem",
    "mdt_disks": "--mdt-disks",
    "ost_disks": "--ost-disks",
    "disk_size": "--disk-size",
    "nvme_sizes": "--nvme",
    "ost_pi": "--ost-pi",
    "root_size": "--root-size",
    "kernel_args": "--kernel-args",
    "disable_nesting": "--disable-nesting",
    "nesting": "--nesting",
    "numa_nodes": "--numa-nodes",
    "no_ksm": "--no-ksm",
    "numa_dist": "--numa-dist",
    "disk_dir": "--disk-dir",
    "disk_cache": "--disk-cache",
    "disk_prealloc": "--disk-prealloc",
    "shmrdma": "--shmrdma",
    "host_node": "--host-node",
    "p2pmem": "--p2pmem",
}

_NO_KSM_DESC = "off (memory not merged, counted in full)"
_NESTING_MAC_ONLY = (
    "note: --nesting is for Macs; elsewhere a guest has nested "
    "virtualization when the host allows it"
)
_NO_KSM_MACOS = (
    "note: --no-ksm does nothing on macOS, which has no page merging (KSM)"
)


def _pin_label(pin: bool | None) -> str:
    return "default" if pin is None else ("on" if pin else "off")


# Flags whose typed spelling differs from the stored one only cosmetically.
_FLAG_NORMALIZERS = {"disk_dir": os.path.normpath}

# Size flags are typed as "500M" and stored as bytes, so they have to be
# compared through the parser -- a straight string compare reported
# `--disk-size 500M` as ignored on a VM that has exactly that.
_SIZE_FLAG_PARSERS = {
    "disk_size": _parse_disk_size,
    "root_size": _parse_root_size,
}


def _explicit_flags(argv: list[str] | None = None) -> set[str]:
    """Which --flags the user actually typed.

    argparse defaults are indistinguishable from a typed value in the
    namespace, and _handle_existing_vm needs the difference to tell
    "user asked for 8G" from "user said nothing and the default is
    4096".  Reading argv is contained and testable.
    """
    argv = sys.argv if argv is None else argv
    seen = set()
    for dest, flag in _RESOURCE_FLAGS.items():
        if any(a == flag or a.startswith(flag + "=") for a in argv):
            seen.add(dest)
    return seen


def _warn_ignored_resource_flags(
    vm: VMInfo, args: argparse.Namespace, argv: list[str] | None = None
) -> None:
    """Warn when an idempotent create silently drops hardware flags.

    `ltvm create co1-single --mem 8192 --ost-disks 6` against an
    existing stopped VM just restarted it with the stored 4096/3 and
    printed "started", with no hint that the flags did nothing.
    """
    _warn_ignored_eth0_speed(vm, getattr(args, "eth0_speed", None))
    ignored = []
    for dest in sorted(_explicit_flags(argv)):
        requested = getattr(args, dest, None)
        if requested is None:
            continue
        current = getattr(vm, dest, None)
        if current is None:
            continue
        parse = _SIZE_FLAG_PARSERS.get(dest)
        if parse is not None:
            if parse(requested) == current:
                continue
            ignored.append(
                f"{_RESOURCE_FLAGS[dest]}: requested {requested}, "
                f"VM has {_size_label(current)}"
            )
        elif dest == "nvme_sizes":
            if requested != current:
                ignored.append(
                    f"--nvme: requested {nvme_summary(requested)}, "
                    f"VM has {nvme_summary(current) or '(none)'}"
                )
        elif str(current) != str(_FLAG_NORMALIZERS.get(dest, str)(requested)):
            ignored.append(
                f"{_RESOURCE_FLAGS[dest]}: requested "
                f"{requested if requested != '' else '(none)'}, "
                f"VM has {current if current != '' else '(none)'}"
            )
    if not ignored:
        return
    print(
        f"warning: {vm.name} already exists; these flags were ignored:",
        file=sys.stderr,
    )
    for line in ignored:
        print(f"  {line}", file=sys.stderr)
    print(
        f"  these are fixed at create time -- "
        f"`ltvm destroy {vm.name}` first to change them",
        file=sys.stderr,
    )


def _warn_ignored_eth0_speed(vm: VMInfo, requested: int | None) -> None:
    """Warn when create gives an existing VM another eth0 speed.

    The speed is not fixed at create time, so the warning names
    `vm set`.  An unset speed is DEFAULT_SPEED on both sides.
    """
    if requested is None:
        return
    current = DEFAULT_SPEED if vm.eth0_speed is None else vm.eth0_speed
    if requested == current:
        return
    label = _speed_label(requested)
    print(
        f"warning: {vm.name} already exists; --eth0-speed was ignored: "
        f"requested {label}, VM has {_speed_label(vm.eth0_speed)}\n"
        f"  `ltvm vm set {vm.name} --eth0-speed {label}` changes it "
        f"on a stopped VM",
        file=sys.stderr,
    )


def _handle_existing_vm(name: str, args: argparse.Namespace) -> bool:
    """If there is a VM *name*, start it as `ltvm start` does, unless it
    runs, and return True.  A running one is left alone, whoever holds it.
    """
    from .cli.util import _stdout_to_stderr

    info_path = SOCKETS / f"{name}.info"
    if not info_path.exists():
        return False
    if getattr(args, "require_new", False):
        die(f"{name} already exists")
    vm = VMInfo.load(name)
    if getattr(args, "ost_pi", None) and args.ost_pi != vm.ost_pi:
        die(f"{name} already exists with a different OST PI layout")
    _warn_ignored_resource_flags(vm, args)
    use_json = bool(args.json)
    started: set[str] = set()
    if _down(vm):
        with _stdout_to_stderr(use_json):
            started = _start([name], getattr(args, "wait", 0))
    elif not use_json:
        print(f"{name}: already running")
    if started:
        done, status = "started", "running"
    else:
        vm = VMInfo.load(name)  # another start may have just booted it
        wait_for_ssh(vm.ssh_host, SSH_TIMEOUT)
        check_layout(vm)
        if not vm.fork_ram:
            register_ssh_name(vm.name, vm.ip)
        done, status = "none", "already running"
    if use_json:
        print(
            json.dumps(
                {
                    "action": done,
                    "name": name,
                    "status": status,
                    "owner_id": vm.owner_id,
                }
            )
        )
    return True


def _image_id(image: str) -> str:
    """Size and mtime of an image or kernel file, or "" if unreadable."""
    from .image_store import image_identity

    try:
        return image_identity(image)
    except OSError:
        return ""


@contextmanager
def _create_addresses(
    name: str, nics: list[NicSpec], explicit_ip: str | None
) -> Iterator[tuple[list[str], list[str]]]:
    """Keep both address families reserved until the new .info is saved."""
    try:
        if any(n.subnet or n.subnet6 for n in nics):
            with alloc_vm_addresses(name, nics, explicit_ip) as addresses:
                yield addresses
        else:
            private_nics = tuple(
                idx
                for idx, nic in enumerate(nics, 1)
                if nic.type not in bridge_addresses.NIC_TYPES
            )
            with alloc_ip(
                name,
                count=1 + len(nics),
                explicit_ip=explicit_ip,
                **({"private_nics": private_nics} if private_nics else {}),
            ) as ips:
                yield ips, [nic_ip6(address) for address in ips[1:]]
    except (bridge_addresses.AddressError, ValueError) as exc:
        die(str(exc))


def _allocate_and_persist_vm(
    args: argparse.Namespace,
    info_path: Path,
    tap: str,
    mac: str,
    os_arts: Any,
    image: str,
    kernel: str,
    kver: str,
    os_id: str,
    base_name: str,
    variant: str,
    extra_nic_types: list[NicSpec],
    disk_size: int,
    root_size: int,
) -> VMInfo:
    """Under the alloc_ip file lock, re-check for a racing create,
    construct the VMInfo, create overlay+backing disks (with inner
    rollback), chown them to the sudo user, and commit the .info
    file.  Returns the saved VMInfo.  The lock is released on exit.
    """
    name = args.name
    backend = whpx_create.backend_for(args)
    from . import vm_fork

    fork_ram = os.environ.get("LTVM_FORK_SOURCE_RAM", "")
    private = os.environ.get("LTVM_FORK_SOURCE_NODES")
    fork_network = ""
    fork_ip = "10.77.0.15"
    if private:
        source = json.loads(Path(private).read_text())
        fork_ram = source["nodes"][name]["ram"]
        fork_ip = source["nodes"][name]["ip"]
        fork_network = source["network"]
    # Allocate IPs for the mgmt NIC + every extra --nic under a file
    # lock so that concurrent creates cannot race and claim the same
    # addresses.  The lock is held until vm.save() commits the .info
    # file, at which point the IPs are visible to peers.
    with ExitStack() as stack:
        if fork_ram:
            stack.enter_context(_ip_alloc_lock())
            ip = fork_ip
            nic_ips: list[str] = []
            nic_ip6s: list[str] = []
            if extra_nic_types:
                nic_ips, nic_ip6s = fork_net.nic_addresses(
                    fork_ip, len(extra_nic_types)
                )
        else:
            ips, nic_ip6s = stack.enter_context(
                _create_addresses(
                    name,
                    extra_nic_types,
                    explicit_ip=getattr(args, "ip", None) or None,
                )
            )
            ip, nic_ips = ips[0], ips[1:]
        # Re-check existence under the alloc_ip lock: the earlier check
        # at the top of the function is unsynchronized so two concurrent
        # `ltvm create <same name>` could both pass it.
        if info_path.exists():
            die(f"VM '{name}' already exists")
        backing = whpx_create.base_image(image) if backend else image
        options = VMOptions.from_args(args)
        if options.p2pmem:
            options = replace(options, p2pmem=str(p2pmem.parse(options.p2pmem)))
        vm = VMInfo(
            **options.info_fields(),
            name=name,
            ip=ip,
            tap="" if fork_ram else tap,
            cluster_fork=bool(os.environ.get(vm_fork.CLUSTER_BOOT))
            and not fork_ram,
            fork_ram=fork_ram,
            fork_network=fork_network,
            mac=mac,
            disk_size=disk_size,
            root_size=root_size,
            image=image,
            kernel=kernel,
            created=int(time.time()),
            base_image=base_name,
            image_id=_image_id(backing),
            kernel_id=_image_id(kernel),
            shmrdma_kmod=shmrdma.image_has_kmod(image),
            os_id=os_id,
            kver=kver,
            arch=os_arts.arch,
            # Track the invoking human.  SUDO_USER preserves the legacy
            # ``sudo ltvm create`` path; the unified privilege model runs
            # the command as the user and elevates only individual writes.
            creator=(os.environ.get("SUDO_USER", "") or getpass.getuser()),
            variant=variant,
            nics=list(extra_nic_types),
            nic_ips=list(nic_ips),
            # Both families remain reserved until this VM state is saved.
            nic_ip6s=nic_ip6s,
            # passthrough_drivers is filled in below, inside the launch
            # umbrella, after we've actually bound each BDF to vfio-pci.
            passthrough_drivers={},
            nvme_sizes=getattr(args, "nvme_sizes", []),
            machine=newest_machine(
                os_arts.arch, whpx.qemu_binary(os_arts.arch) if backend else ""
            ),
            backend=backend,
        )
        problem = numa_problem(
            vm.vcpus,
            vm.mem,
            vm.numa_nodes,
            vm.shared_ram and not backend,
            vm.arch,
        )
        if problem:
            die(problem)
        if backend:
            whpx_create.check_vm(vm)

        if vm.fork_ram and vm.numa_nodes > 1:
            # QEMU would make it as big as the first node.
            with open(vm.fork_ram, "wb") as ram_file:
                ram_file.truncate(vm.mem << 20)

        if _create_disks(vm, backing):
            _chown_disks_to_sudo_user(vm)

        vm.save()
    # Lock released; IP is now committed.
    return vm


def _print_create_report(vm: VMInfo, args: argparse.Namespace) -> None:
    """Print the final create outcome (JSON or human)."""
    if args.json:
        print(
            json.dumps(
                {
                    "action": "created",
                    "name": vm.name,
                    "status": "running",
                    "owner_id": vm.owner_id,
                }
            )
        )
    elif not getattr(args, "_quiet", False):
        print(
            f"VM created: {vm.name}\n"
            f"  ip:    {vm.ip}\n"
            f"  pid:   {vm.pid}\n"
            f"  owner: {vm.owner_id}\n"
            + (
                f"  disks: those of {vm.disks_from}, shared"
                if vm.disks_from
                else f"  disks: {vm.mdt_disks} MDT + {vm.ost_disks} OST"
                + (", shared" if vm.share_disks else "")
                + _disk_option_desc(vm.disk_dir, vm.disk_prealloc)
            )
            + f"\n  cache: {_cache_desc(vm)}"
            + (f"\n  OST PI: {vm.ost_pi}" if vm.ost_pi else "")
            + (
                f"\n  nvme:  {nvme_summary(vm.nvme_sizes)}"
                if vm.nvme_sizes
                else ""
            )
        )


def _disk_option_desc(disk_dir: str, prealloc: str) -> str:
    """The disk options in use, as ", in DIR, preallocated (MODE)"."""
    parts = []
    if disk_dir:
        parts.append(f"in {disk_dir}")
    if prealloc:
        parts.append(f"preallocated ({prealloc})")
    return "".join(f", {p}" for p in parts)


def _cache_desc(vm: VMInfo) -> str:
    """The QEMU cache mode of *vm*'s disks, as `create` reports it."""
    mode = vm.cache_mode + ("" if vm.disk_cache else " (default)")
    has_data = vm.mdt_disks + vm.ost_disks > 0 or vm.disks_from
    if has_data and vm.data_cache_mode != vm.cache_mode:
        return f"{mode}, {vm.data_cache_mode} on the shared data disks"
    return mode


def _print_create_plan(
    args: argparse.Namespace,
    *,
    exists: bool,
    tap: str,
    mac: str,
    image: str,
    kernel: str,
    kver: str,
    os_target: str,
    variant: str,
    extra_nic_types: list[NicSpec],
    disk_size: int,
    root_size: int,
) -> None:
    """Report what `create` would do, for --dry-run."""
    size_mb = disk_size // (1024 * 1024)
    root_mb = root_size // (1024 * 1024)
    plan: dict[str, Any] = {
        "action": "would-create",
        "name": args.name,
        "backend": whpx_create.name_of(whpx_create.backend_for(args)),
        "already_exists": exists,
        "target": os_target,
        "variant": variant,
        "arch": getattr(args, "arch", None) or os_arch_of(image),
        "disable_nesting": getattr(args, "disable_nesting", False),
        "nesting": getattr(args, "nesting", False),
        "kernel": kernel,
        "kernel_version": kver,
        "image": image,
        "vcpus": args.vcpus,
        "mem_mb": args.mem,
        "mdt_disks": args.mdt_disks,
        "ost_disks": args.ost_disks,
        "disk_size_mb": size_mb,
        "root_size_mb": root_mb,
        "ip": getattr(args, "ip", None),
        "tap": tap,
        "mac": mac,
        "extra_nics": [str(n) for n in extra_nic_types],
        "kernel_args": getattr(args, "kernel_args", ""),
        "numa_nodes": getattr(args, "numa_nodes", 0) or 0,
        "numa_dist": getattr(args, "numa_dist", "") or "",
        "no_ksm": bool(getattr(args, "no_ksm", False)),
        "pin": getattr(args, "pin", None),
        "l3_bind": getattr(args, "l3_bind", None),
        "page_reporting": getattr(args, "page_reporting", None),
        "guest_reclaim": getattr(args, "guest_reclaim", None),
        "init_on_free": getattr(args, "init_on_free", None),
        "kdump": getattr(args, "kdump", None),
        "share_disks": bool(getattr(args, "share_disks", False)),
        "disks_from": getattr(args, "disks_from", None) or "",
        "disk_dir": getattr(args, "disk_dir", "") or "",
        "disk_cache": getattr(args, "disk_cache", "") or "",
        "disk_prealloc": getattr(args, "disk_prealloc", "") or "",
        "nvme_sizes": getattr(args, "nvme_sizes", []),
        "ost_pi": getattr(args, "ost_pi", None) or "",
        "eth0_speed": getattr(args, "eth0_speed", None),
        "owner_id": getattr(args, "owner_id", None),
    }
    if args.json:
        print(json.dumps(plan))
        return

    if exists:
        print(
            f"VM '{args.name}' already exists -- create would converge it "
            f"(and start it if stopped) rather than build the below."
        )
    print(f"Would create VM: {args.name}")
    if plan["backend"] == whpx.BACKEND:
        print("  backend: whpx")
    print(f"  target:  {os_target} (variant={variant})")
    print(f"  kernel:  {kver}")
    print(f"           {kernel}")
    print(f"  image:   {image}")
    print(f"  cpu/mem: {args.vcpus} vcpus, {args.mem} MB")
    if plan["disable_nesting"]:
        print("  nesting: disabled")
    if plan["nesting"]:
        print("  nesting: on (macOS)")
    if getattr(args, "numa_nodes", 0):
        print(f"  numa:    {args.numa_nodes} nodes")
    if getattr(args, "numa_dist", ""):
        print(f"  dist:    {args.numa_dist}")
    if plan["no_ksm"]:
        print(f"  ksm:     {_NO_KSM_DESC}")
    if plan["pin"] is not None:
        print(f"  pin:     {'on' if plan['pin'] else 'off'}")
    if plan["l3_bind"] is not None:
        print(f"  l3 bind: {'on' if plan['l3_bind'] else 'off'}")
    if plan["page_reporting"] is not None:
        print(f"  reports: {page_reporting.label(plan['page_reporting'])}")
    if plan["guest_reclaim"] is not None:
        print(f"  reclaim: {guest_reclaim.label(plan['guest_reclaim'])}")
    if plan["init_on_free"] is not None:
        print(f"  zeroing: {guest_reclaim.label(plan['init_on_free'])}")
    if plan["kdump"] is not None:
        print(f"  kdump:   {host_dump.label(plan['kdump'])}")
    if getattr(args, "disks_from", None):
        print(f"  disks:   those of {args.disks_from}, shared")
    else:
        print(
            f"  disks:   {args.mdt_disks} MDT + {args.ost_disks} OST "
            f"@ {size_mb}M each"
            + (", shared" if getattr(args, "share_disks", False) else "")
            + _disk_option_desc(
                getattr(args, "disk_dir", "") or "",
                getattr(args, "disk_prealloc", "") or "",
            )
        )
    planned = VMInfo(
        name=args.name,
        ip="",
        mdt_disks=args.mdt_disks,
        ost_disks=args.ost_disks,
        share_disks=plan["share_disks"],
        disks_from=plan["disks_from"],
        disk_cache=plan["disk_cache"],
    )
    print(f"  cache:   {_cache_desc(planned)}")
    if plan["ost_pi"]:
        print(f"  OST PI:  {plan['ost_pi']}")
    if plan["nvme_sizes"]:
        print(f"  nvme:    {nvme_summary(plan['nvme_sizes'])}")
    print(f"  root:    {_size_label(root_size)}")
    # The IP is claimed under a lock by the step this stops short of, so
    # there is no honest way to name the one a real run would get.
    print(f"  ip:      {getattr(args, 'ip', None) or 'next free (auto)'}")
    print(f"  tap/mac: {tap} / {mac}")
    if extra_nic_types:
        print(
            f"  nics:    eth0 (mgmt) + "
            f"{', '.join(str(n) for n in extra_nic_types)}"
        )
    if getattr(args, "kernel_args", ""):
        print(f"  cmdline: + {args.kernel_args}")
    print(f"  owner:   {getattr(args, 'owner_id', None)}")
    print("Nothing was written.  Re-run without --dry-run to create it.")


def os_arch_of(image: str) -> str | None:
    """Best-effort arch from an artifact path (…/<target>/<arch>/…).

    Only for the dry-run report, where naming the arch that was actually
    resolved beats echoing the flag the user may not have passed.
    """
    parts = Path(image).parts
    for i, part in enumerate(parts):
        if part == "artifacts" and i + 2 < len(parts):
            return parts[i + 2]
    return None


def _resolve_os_and_kernel(
    args: argparse.Namespace, extra_nic_types: list[NicSpec] | None = None
) -> tuple:
    """Resolve the OS target + kernel + image for create, and read
    the kernel version from meta.json.  Mutates args.mem to the
    target's default if the user didn't pass --mem.  Prints the
    "using default target" banner when every artifact is defaulted.

    Returns (os_arts, image, kernel, kver, os_target, variant).
    """
    from .cli.util import arch_for

    os_target = getattr(args, "target", "") or ""
    explicit_image = getattr(args, "image", "")
    explicit_kernel = getattr(args, "kernel", "")
    variant = getattr(args, "variant", None) or "base"
    defaulted_target = not os_target
    if defaulted_target:
        os_target = DEFAULT_TARGET
    # as build does: rocky9-64k is aarch64 wherever it is created
    arch = arch_for(os_target, getattr(args, "arch", None))
    # Pass explicit_kernel (a name, not a path) through to resolve_os_artifacts
    # which will find the right kernel dir and pair the correct image with it.
    os_arts = resolve_os_artifacts(
        os_target, arch=arch, kernel=explicit_kernel or None, variant=variant
    )
    if explicit_image and os.path.islink(explicit_image):
        # The overlay must name the file, not a pointer a rebuild moves.
        explicit_image = os.path.realpath(explicit_image)
    image = explicit_image or str(os_arts.image)
    kernel = str(os_arts.kernel)
    # If the user didn't pass --mem, fall back to the target's default
    # (rocky10 needs 4096; others use 2048).  argparse default is None
    # so we can distinguish "user said 2048" from "user said nothing".
    if args.mem is None:
        args.mem = os_arts.default_mem
    # Suppressed under --json: this is a human banner, and printing it
    # on stdout ahead of the JSON document made `ltvm create --json`
    # unparseable for exactly the callers --json exists for.  It only
    # appeared when the target was defaulted, which is why it survived.
    if (
        defaulted_target
        and not explicit_image
        and not explicit_kernel
        and not getattr(args, "json", False)
    ):
        kver_short = os_arts.kernel.parent.name
        disk_desc = (
            f"mdt={args.mdt_disks} ost={args.ost_disks}"
            if (args.mdt_disks or args.ost_disks)
            else "no data disks"
        )
        nic_desc = (
            f" nics={','.join(str(n) for n in extra_nic_types)}"
            if extra_nic_types
            else ""
        )
        image_meta = load_meta_safe(Path(os_arts.image).parent / "meta.json")
        lver = (image_meta or {}).get("lustre_version")
        lustre_desc = f" lustre={lver}" if lver else " (no lustre baked in)"
        print(
            f"using default target: {os_target} "
            f"(kernel: {kver_short};{lustre_desc}; "
            f"vcpus={args.vcpus} mem={args.mem}MB {disk_desc}{nic_desc})"
        )

    # Read kernel version from meta.json next to the kernel binary
    kernel_meta = Path(kernel).parent / "meta.json"
    meta = load_meta_safe(kernel_meta)
    if meta is None or not meta.get("kernel_version"):
        raise RuntimeError(
            f"kernel meta.json missing kernel_version: {kernel_meta}"
        )
    kver = meta["kernel_version"]

    feats = shmrdma_req.features_of(
        getattr(args, "shmrdma", "") or "",
        extra_nic_types or [],
        getattr(args, "host_node", -1),
        getattr(args, "p2pmem", "") or "",
    )
    backend = whpx_create.backend_for(args)
    if backend:
        feats -= {shmrdma_req.HOST_NODE, shmrdma_req.P2PMEM}
    if feats:
        target = shmrdma_req.Target(
            os_target,
            explicit_kernel or None,
            image=Path(image),
            kernel_dir=Path(kernel).parent,
            arch=arch,
        )
        why = shmrdma_req.refusal(feats, target, backend=backend)
        if why:
            die(why)
    if getattr(args, "p2pmem", "") and shmrdma.image_has_p2pmem(image) is False:
        die(_P2PMEM_NO_KMOD.format(image=image))

    return os_arts, image, kernel, kver, os_target, variant


_P2PMEM_NO_KMOD = (
    "--p2pmem: the image {image} has no ltvm_p2pmem.ko (built before "
    "--p2pmem, or for a kernel without P2PDMA, such as EL8's); rebuild "
    "it with `ltvm build image`"
)


def shmrdma_socket_message(value: str, problem: str) -> str:
    """Why a --shmrdma value is refused.  It takes an optional value, so a
    positional written after it is taken as its socket."""
    return (
        f"--shmrdma took {value!r} as its socket: put --shmrdma after the "
        f"VM name, target and node specs, or give --shmrdma=SOCKET (the "
        f"{problem})"
    )


def _check_shmrdma_socket(value: str) -> None:
    """--shmrdma takes 'auto' or an absolute socket path."""
    from .nic_spec import socket_path_problem

    if value == "auto":
        return
    problem = socket_path_problem(value)
    if problem:
        die(shmrdma_socket_message(value, problem))


def _check_shmrdma_image(vm: VMInfo, shm: str) -> None:
    """Refuse --shmrdma *shm* on what *vm* lacks: the guest module in its
    image, or what the host needs."""
    t = shmrdma_req.Target(
        vm.os_id,
        image=Path(vm.image),
        kernel_dir=Path(vm.kernel).parent,
        arch=vm.arch or None,
        has_kmod=shmrdma.vm_has_kmod(vm),
    )
    why = shmrdma_req.refusal(
        shmrdma_req.features_of(shm, [], -1), t, backend=vm.backend
    )
    if why:
        die(why)


def _validate_create_bounds(
    args: argparse.Namespace,
) -> tuple[list[NicSpec], list[str]]:
    """Validate bounds/specs that must die() before any on-disk VM
    state is touched.  Returns (extra_nic_types, passthrough_bdfs).
    """
    # Validate vCPU and memory bounds.  argparse accepts any int (and
    # 0/negative values would crash QEMU AFTER vm.save() committed
    # the .info file -- leaving a half-created VM that requires
    # manual destroy).
    if args.vcpus is not None and args.vcpus <= 0:
        die(f"--vcpus must be > 0 (got {args.vcpus})")
    if args.mem is not None and args.mem <= 0:
        die(f"--mem must be > 0 (got {args.mem})")
    if getattr(args, "shmrdma", ""):
        _check_shmrdma_socket(args.shmrdma)
    backend = whpx_create.backend_for(args)
    problem = host_node_problem(getattr(args, "host_node", -1), backend=backend)
    if problem:
        die(problem)

    # Disk count bounds: vda is the rootfs, leaving vdb..vdz for
    # MDT+OST.  Past 25 letters we'd write /dev/vd{ etc. into the
    # test framework's cfg/local.sh.
    total_data_disks = (args.mdt_disks or 0) + (args.ost_disks or 0)
    if total_data_disks > 25:
        die(
            f"too many data disks ({total_data_disks}) -- "
            f"max 25 (vdb..vdz); got mdt={args.mdt_disks} "
            f"ost={args.ost_disks}"
        )

    # Parse + validate any extra NICs.  The mgmt NIC (eth0) is always
    # created; --nic adds NICs on top of it.  Invalid specs die() now
    # so we don't half-create the VM.
    extra_nic_types = parse_nics(getattr(args, "nic", None) or [])
    # Subnet conflicts must fail before artifacts or VM state are written.
    network_issue = nic_network_problem(extra_nic_types)
    if network_issue:
        die(network_issue)
    problem = nic_numa_problem(
        extra_nic_types, getattr(args, "numa_nodes", 0) or 0
    )
    if problem:
        die(problem)
    if getattr(args, "p2pmem", ""):
        problem = p2pmem.problem(
            args.p2pmem, getattr(args, "shmrdma", "") or "", extra_nic_types
        )
        if problem:
            die(problem)

    if backend:
        whpx_create.check_args(args, extra_nic_types)

    # Passthrough NICs: pre-flight checks (no side effects) so a bad
    # spec or a missing IOMMU fails before we touch VM state on disk.
    # The actual vfio bind happens later in the launch block, inside
    # the rollback umbrella so a failed create rebinds the device.
    passthrough_bdfs = [n.bdf for n in extra_nic_types if n.bdf]
    if passthrough_bdfs:
        from ltvm_pkg import vfio as _vfio

        if not _vfio.iommu_enabled():
            die(
                "passthrough requires host IOMMU; boot with "
                "intel_iommu=on (or amd_iommu=on) on the host kernel cmdline "
                "and ensure /sys/kernel/iommu_groups/ is non-empty."
            )
        seen: set[str] = set()
        for bdf in passthrough_bdfs:
            if not (Path("/sys/bus/pci/devices") / bdf).is_dir():
                die(
                    f"passthrough device {bdf!r} not found in /sys/bus/pci/devices"
                )
            if bdf in seen:
                die(f"passthrough device {bdf} listed twice for this VM")
            seen.add(bdf)
        _check_passthrough_conflicts(passthrough_bdfs)

    return extra_nic_types, passthrough_bdfs


def _validate_failover_disks(args: argparse.Namespace) -> VMInfo | None:
    """Check --share-disks and --disks-from; return the VM whose disks
    a failover partner attaches, or None.

    A partner gets no disks of its own, so its /dev/vd* names match its
    primary's.  It refuses a chain (a partner of a partner) and a
    primary that another partner already shares: QEMU's share-rw lets
    any number of writers in, and only this check keeps it at two.
    """
    share = bool(getattr(args, "share_disks", False))
    owner_name = getattr(args, "disks_from", None) or ""
    if not owner_name:
        return None
    if share:
        die("--share-disks and --disks-from exclude each other")
    _validate_vm_name_for_lookup(owner_name)
    if owner_name == args.name:
        die(f"--disks-from {owner_name}: a VM cannot share its own disks")
    typed = _explicit_flags() & {"mdt_disks", "ost_disks"}
    if any(getattr(args, d, 0) for d in typed):
        die(
            "--disks-from attaches the other VM's disks; it takes no "
            "--mdt-disks or --ost-disks of its own"
        )
    args.mdt_disks = 0
    args.ost_disks = 0
    try:
        owner = VMInfo.load(owner_name)
    except VMNotFound:
        die(f"--disks-from {owner_name}: no such VM")
    if whpx_create.backend_for(args) != owner.backend:
        die(
            f"--disks-from {owner_name}: Windows and native QEMU "
            "cannot share the data disks"
        )
    if owner.disks_from:
        die(
            f"--disks-from {owner_name}: that VM attaches the disks of "
            f"{owner.disks_from!r}; name {owner.disks_from!r} instead"
        )
    if not owner.share_disks:
        die(
            f"--disks-from {owner_name}: that VM was not created with "
            f"--share-disks, so its QEMU locks its disks against a second "
            f"writer"
        )
    if not owner.mdt_disks + owner.ost_disks:
        die(f"--disks-from {owner_name}: that VM has no data disks")
    for other in VMInfo.all_names():
        if other in (args.name, owner_name):
            continue
        try:
            if VMInfo.load(other).disks_from == owner_name:
                die(
                    f"--disks-from {owner_name}: {other!r} already "
                    f"shares its disks; a failover pair has two VMs"
                )
        except (VMNotFound, ValueError):
            continue
    return owner


def _validate_disk_options(args: argparse.Namespace) -> None:
    """Check --disk-dir, --disk-cache and --disk-prealloc, normalizing
    them on *args* ("" when not given).

    The directory must already exist: an unmounted mount point is the
    usual reason one does not, and creating it would put the disks on
    the wrong filesystem. A shared disk must be cache=none on both sides.
    """
    disk_dir = getattr(args, "disk_dir", None) or ""
    cache = getattr(args, "disk_cache", None) or ""
    prealloc = getattr(args, "disk_prealloc", None) or ""
    if cache and cache not in DISK_CACHE_MODES:
        die(f"--disk-cache {cache}: not one of {', '.join(DISK_CACHE_MODES)}")
    if prealloc and prealloc not in DISK_PREALLOC_MODES:
        die(
            f"--disk-prealloc {prealloc}: not one of "
            f"{', '.join(DISK_PREALLOC_MODES)}"
        )
    if disk_dir:
        if not os.path.isabs(disk_dir):
            die(f"--disk-dir {disk_dir}: must be an absolute path")
        # QEMU's -drive option parser splits on commas, and the .info
        # file is one key per line.
        if "," in disk_dir or any(ord(c) < 0x20 for c in disk_dir):
            die(f"--disk-dir {disk_dir!r}: no commas or control characters")
        disk_dir = os.path.normpath(disk_dir)
        if not os.path.isdir(disk_dir):
            die(
                f"--disk-dir {disk_dir}: no such directory (ltvm does not "
                f"create it; mount or make it first)"
            )
    if getattr(args, "disks_from", None) and not getattr(
        args, "nvme_sizes", []
    ):
        if disk_dir or prealloc:
            die(
                "--disks-from attaches the other VM's disks; it takes no "
                "--disk-dir or --disk-prealloc of its own"
            )
    if cache and cache != "none":
        if getattr(args, "disks_from", None) or getattr(
            args, "share_disks", False
        ):
            die(
                f"--disk-cache {cache}: shared disks are always cache=none, "
                f"so that both QEMUs see each other's writes"
            )
    if whpx_create.backend_for(args):
        whpx_create.check_disk_options(args, disk_dir)
    args.disk_dir = disk_dir
    args.disk_cache = cache
    args.disk_prealloc = prealloc


def _check_passthrough_conflicts(bdfs: list[str]) -> None:
    """Refuse a BDF already claimed by another VM.

    vfio.py's own docstring says "refusing two VMs claiming the same
    BDF" is the caller's job, and nothing did it.  bind_to_vfio()
    returns None for a device already on vfio-pci, so the second VM
    recorded an empty from-driver and cmd_destroy skipped it: destroy
    the *first* VM and the device is rebound to its host driver while
    the second VM's QEMU still holds it; destroy the second and the
    device stays on vfio-pci forever.
    """
    for other in VMInfo.all_names():
        try:
            vm = VMInfo.load(other)
        except (VMNotFound, ValueError):
            continue
        clash = sorted(set(bdfs) & set(vm.passthrough_drivers))
        if clash:
            die(
                f"passthrough device(s) {', '.join(clash)} already "
                f"assigned to VM {other!r}.\n"
                f"  A PCI device can be passed to one VM at a time -- "
                f"`ltvm destroy {other}` first, or pick another device."
            )


def _checked(cmd: list[str]) -> None:
    """Run *cmd* with check=True and surface stderr if it fails.

    subprocess.CalledProcessError's default str() is just rc + argv;
    captured stderr is hidden on the .stderr attribute and never
    printed.  Wrap so the actual tool error reaches the user.
    """
    try:
        run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        msg = (e.stderr or "").strip() or (e.stdout or "").strip()
        if msg:
            raise RuntimeError(
                f"{cmd[0]} failed (rc={e.returncode}): {msg}"
            ) from e
        raise


def _sudo_checked(cmd: list[str]) -> None:
    """``_checked`` variant that runs *cmd* under sudo.

    Used for VM_DIR writes (overlay/disks/.info) since /opt/qemu-vms
    is root-owned by ``ltvm install``.  Snapshot/restore on already-
    chowned files keep using plain ``_checked`` so they don't gratuitously
    sudo when the file is already user-owned.
    """
    r = sudo_run(cmd, check=False, quiet=True)
    if r.returncode != 0:
        msg = (r.stderr or "").strip() or (r.stdout or "").strip()
        if msg:
            raise RuntimeError(
                f"sudo {cmd[0]} failed (rc={r.returncode}): {msg}"
            )
        raise RuntimeError(f"sudo {cmd[0]} failed (rc={r.returncode})")


def _user_can_write(directory: Path) -> bool:
    return os.geteuid() != 0 and os.access(directory, os.W_OK | os.X_OK)


def _create_overlay(
    vm: VMInfo, image: str, overlay: Path, make: Callable[[list[str]], None]
) -> None:
    """Make *overlay*, a root disk for *vm* over *image*."""
    make(
        [
            QEMU_IMG,
            "create",
            "-f",
            "qcow2",
            "-b",
            whpx.backing_ref(vm, image) if vm.backend else image,
            "-F",
            "qcow2" if vm.backend else "raw",
            str(overlay),
        ],
    )

    # Grow the qcow2 virtual disk so the VM has room for Lustre
    # modules, logs, etc.  The ext4 filesystem is resized on first
    # boot (rc.local).
    make([QEMU_IMG, "resize", str(overlay), str(vm.root_size)])


def _create_disks(vm: VMInfo, image: str) -> bool:
    """Create overlay + backing disks for *vm*.  On any failure,
    unlink everything already created (best-effort) and re-raise so
    we don't leave orphan files for the next `ltvm create <same name>`
    to trip on.  The .info file isn't written yet so cmd_doctor can't
    see these orphans either, which makes manual recovery awkward.

    Returns True when the files were made as root and belong to the
    invoking user instead.
    """
    # The overlays/sockets dirs are normally created by `ltvm install`
    # (host_setup.install_scripts).  vm_net._ip_lock() also auto-creates
    # VM_DIR before we get here, so we can land in a state where VM_DIR
    # exists but its subdirs don't.  Mirror that behavior so qemu-img
    # doesn't fail with a bare ENOENT.
    # VM_DIR/overlays may already exist (created by `ltvm install` as
    # root), in which case mkdir is a no-op for the user.  If absent
    # (fresh install or LTVM_VM_DIR override) we sudo to create it
    # alongside the parent so the qemu-img writes below succeed.
    if not vm.overlay_path.parent.exists():
        try:
            vm.overlay_path.parent.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            sudo_run(
                ["mkdir", "-p", str(vm.overlay_path.parent)],
                quiet=True,
            )
    # A shared VM_DIR is group-writable; the classic one is root-owned
    # and the images are made via sudo.
    as_user = _user_can_write(vm.overlay_path.parent)
    if as_user and os.path.exists(image) and not os.access(image, os.R_OK):
        die(
            f"{image} is not readable by {getpass.getuser()}; its owner can "
            f"fix that with `ltvm doctor --fix` or `chmod a+r {image}`"
        )
    make = _checked if as_user else _sudo_checked
    # --disk-dir is the user's own directory, written as the user when
    # they can and through sudo (then chowned back) when not, as the
    # overlays directory is.
    disks_as_user = (
        _user_can_write(vm.disk_dir_path) if vm.disk_dir else as_user
    )
    make_disk = _checked if disks_as_user else _sudo_checked
    data_disks = vm.disk_paths()
    disks = data_disks + vm.nvme_paths()
    sizes = [vm.disk_size] * len(data_disks) + vm.nvme_sizes
    try:
        _create_overlay(vm, image, vm.overlay_path, make)

        for disk, size in zip(disks, sizes):
            if vm.backend:
                whpx_create.data_disk(vm, disk, size, make_disk)
            elif vm.disk_prealloc:
                _create_preallocated_disk(vm, disk, size, make_disk)
            else:
                make_disk(["truncate", "-s", str(size), str(disk)])
    except BaseException:
        leftovers = [vm.overlay_path, *disks]
        stuck: list[Path] = []
        for f in leftovers:
            try:
                f.unlink(missing_ok=True)
            except PermissionError:
                stuck.append(f)
        if stuck:
            sudo_run(
                ["rm", "-f", *(str(f) for f in stuck)],
                check=False,
                quiet=True,
            )
        raise
    return not (as_user and disks_as_user)


def _create_preallocated_disk(
    vm: VMInfo, disk: Path, size: int, make: Callable[[list[str]], None]
) -> None:
    """Create one fully allocated data disk.

    falloc reserves the blocks without writing them.  When the
    filesystem will not take it, write the zeros instead (full), and
    record that in the VM.
    """

    def create(mode: str) -> None:
        make(
            [
                QEMU_IMG,
                "create",
                "-q",
                "-f",
                "raw",
                "-o",
                f"preallocation={mode}",
                str(disk),
                str(size),
            ]
        )

    if vm.disk_prealloc != "falloc":
        create(vm.disk_prealloc)
        return
    try:
        create("falloc")
    except RuntimeError as e:
        if "No space left" in str(e):
            raise
        print(
            f"{vm.name}: preallocation=falloc failed in {disk.parent} "
            f"({e}); writing the disks out in full instead",
            file=sys.stderr,
        )
        vm.disk_prealloc = "full"
        create("full")


def _chown_disks_to_sudo_user(vm: VMInfo) -> None:
    """Hand ownership of the disk images to the invoking user so
    snapshot/restore (which run qemu-img without sudo) keep working.

    The files were just created via ``_sudo_checked`` and are
    therefore root-owned; sudo-chown them back.  Honors ``SUDO_USER``
    when ltvm is itself invoked under sudo (legacy path); otherwise
    uses ``getpass.getuser()`` (the unified-privilege path).
    """
    import getpass as _getpass

    target_user = os.environ.get("SUDO_USER") or _getpass.getuser()
    if target_user == "root":
        return  # nothing to hand off

    files = [vm.overlay_path, *vm.disk_paths(), *vm.nvme_paths()]
    sudo_run(
        ["chown", f"{target_user}:", *(str(f) for f in files)],
        check=False,
        quiet=True,
    )


def _launch_and_wait(
    vm: VMInfo, passthrough_bdfs: list[str], wait_seconds: int = 0
) -> None:
    """Bind any passthrough devices to vfio-pci, launch QEMU, wait
    for SSH and seed the kdump boot.  The caller wraps this in an
    except/_rollback_launch_failure block so a launch failure restores
    host networking state.
    """
    # Bind any passthrough devices to vfio-pci and record the from-
    # driver for destroy-time rebind.  Inside the rollback umbrella
    # so a launch failure restores host networking.
    if passthrough_bdfs:
        from ltvm_pkg import vfio as _vfio

        for bdf in passthrough_bdfs:
            try:
                from_drv = _vfio.bind_to_vfio(bdf)
            except _vfio.VfioError as e:
                die(f"passthrough {bdf}: {e}")
            vm.passthrough_drivers[bdf] = from_drv or ""
        vm.save()
    if vm.cluster_fork:
        from . import vm_fork

        vm_fork.boot_node(
            vm,
            Path(os.environ[vm_fork.CLUSTER_BOOT]),
            wait_seconds,
            SSH_TIMEOUT,
        )
    else:
        launch_qemu(vm, wait_seconds=wait_seconds)
    _finish_boot(vm)


def _finish_boot(vm: VMInfo, *, register_first: bool = False) -> None:
    """What follows every launch of *vm*'s QEMU: wait for its ssh, and
    set up and check what the guest needs.

    *register_first* puts its name in /etc/hosts before the wait, so that
    one that times out leaves a VM the user can still ssh to.  A create
    does not: it is undone when it fails.
    """
    # Repeating deploy_ssh_key costs little, and sets up a VM whose create
    # was interrupted before it.
    provision_vm_ssh(vm, SSH_TIMEOUT, register_before_wait=register_first)
    check_layout(vm)
    _seed_kdump_boot(vm)
    _check_nic_numa(vm)
    _check_shmrdma_nics(vm)
    _check_p2pmem(vm)


def _rollback_launch_failure(vm: VMInfo) -> None:
    """Unwind the post-vm.save() phase on failure: preserve QEMU log,
    kill QEMU, destroy artifacts, unregister SSH name, rebind any
    vfio'd passthrough devices.  Each step is best-effort and logs
    (to stderr) rather than raising -- the original exception is what
    should surface to the caller.
    """
    # Best-effort cleanup of overlay/disks/.info/TAP.  If any
    # individual cleanup step fails, swallow it -- the original
    # exception is what we want to surface to the user.
    # Preserve the QEMU log out-of-band first; _destroy_vm_artifacts
    # erases it and the stderr message points users at a path that
    # no longer exists.
    if vm.log_path.exists():
        try:
            preserved = vm.log_path.with_suffix(".log.failed")
            vm.log_path.rename(preserved)
            print(
                f"  QEMU log preserved at {preserved}",
                file=sys.stderr,
            )
        except OSError as e:
            print(
                f"  rollback: preserving QEMU log failed: {e}",
                file=sys.stderr,
            )
    # Log (don't swallow silently) so a later investigator can see
    # which cleanup step failed; continue through the remaining
    # steps regardless.
    try:
        kill_qemu(vm)
    except (Exception, SystemExit) as e:
        # SystemExit: kill_qemu dies when QEMU will not go.
        print(f"  rollback: kill_qemu failed: {e}", file=sys.stderr)
    try:
        _destroy_vm_artifacts(vm.name)
    except Exception as e:
        print(
            f"  rollback: _destroy_vm_artifacts failed: {e}",
            file=sys.stderr,
        )
    try:
        if not vm.fork_ram:
            unregister_ssh_name(vm.name, vm.ip)
    except Exception as e:
        print(
            f"  rollback: unregister_ssh_name failed: {e}",
            file=sys.stderr,
        )
    # Rebind any vfio'd devices back to their original drivers so
    # the host's network state is unchanged from a failed create.
    if vm.passthrough_drivers:
        from ltvm_pkg import vfio as _vfio

        for bdf, drv in vm.passthrough_drivers.items():
            if not drv:
                continue
            try:
                _vfio.rebind(bdf, drv)
            except Exception as e:
                print(
                    f"  rollback: rebind {bdf} -> {drv} failed: {e}",
                    file=sys.stderr,
                )


def cmd_create(args: argparse.Namespace) -> None:
    with ExitStack() as held:
        _cmd_create(args, held)


def _cmd_create(args: argparse.Namespace, held: ExitStack) -> None:
    """cmd_create.  *held* gets the artifacts' lock, from the choice of
    the kernel and image until the VM's record names them: a fetch
    prunes what no record names."""
    name = args.name
    _validate_vm_name(name)

    # Resolve once in the invoking create process.  This is creation metadata,
    # not an authorization check: an idempotent create of an existing VM keeps
    # that VM's persisted owner unchanged.
    try:
        args.owner_id = resolve_owner_id(getattr(args, "owner_id", None))
    except ValueError as e:
        die(str(e))
    kernel_args = getattr(args, "kernel_args", None)
    if getattr(args, "timewarp", False):
        from .timewarp import tickless_args

        if getattr(args, "share_disks", False) or getattr(
            args, "disks_from", ""
        ):
            die("--timewarp cannot run with shared data disks")
        try:
            kernel_args = tickless_args(kernel_args or "")
        except ValueError as e:
            die(str(e))
    args.kernel_args = _validate_kernel_args(kernel_args)
    args.nvme_sizes = [
        parse_nvme_size(size) for size in getattr(args, "nvme", None) or []
    ]
    if mode := getattr(args, "ost_pi", None):
        from . import nvme_pi

        if problem := nvme_pi.layout_problem(mode, args.ost_disks):
            die(problem)
        if getattr(args, "share_disks", False) or getattr(
            args, "disks_from", None
        ):
            die("--ost-pi cannot be used with shared failover disks")
        if getattr(args, "timewarp", False):
            die("--ost-pi cannot be used with --timewarp")
    if getattr(args, "no_ksm", False) and is_macos():
        print(_NO_KSM_MACOS, file=sys.stderr)
    if getattr(args, "nesting", False) and not is_macos():
        print(_NESTING_MAC_ONLY, file=sys.stderr)
    if (getattr(args, "numa_nodes", 0) or 0) < 0:
        die(f"--numa-nodes must be >= 0 (got {args.numa_nodes})")
    # Before the existing-VM check, which compares the stored table with
    # this spelling, and so that a bad table writes nothing.  An existing
    # VM keeps its layout, so only a new one must fit --numa-nodes.
    try:
        args.numa_dist = numa_dist.resolve(
            getattr(args, "numa_dist", None),
            getattr(args, "numa_dist_file", None),
            None
            if (SOCKETS / f"{name}.info").exists()
            else getattr(args, "numa_nodes", 0) or 0,
        )
    except numa_dist.NumaDistError as e:
        die(str(e))

    dry_run = getattr(args, "dry_run", False)
    info_path = SOCKETS / f"{name}.info"
    exists = info_path.exists()

    # Say what is about to happen before the first thing that can
    # block.  An existing running VM goes straight into a silent wait
    # for ssh, which from the outside is indistinguishable from a hang
    # -- and that is the case where the VM is in trouble.
    if not dry_run and not args.json:
        print(
            f"{name}: {'converging existing VM' if exists else 'creating'}",
            flush=True,
        )

    # _handle_existing_vm converges an existing VM (it can start one), so
    # a dry run reports the name is taken rather than calling it.
    if not dry_run and _handle_existing_vm(name, args):
        return

    extra_nic_types, passthrough_bdfs = _validate_create_bounds(args)
    shared_owner = _validate_failover_disks(args)
    _validate_disk_options(args)

    # Refuse now rather than letting two VMs fight over one host TAP
    # once they are both running (see check_tap_collision).  Read-only,
    # so a dry run runs it too -- a collision is exactly the kind of
    # thing you want surfaced before committing.
    check_tap_collision(name, len(extra_nic_types))

    tap = tap_for_name(name)
    mac = mac_for_name(name)

    if not dry_run:
        from . import artifact_lock
        from .cli.util import arch_for
        from .target_config import ARTIFACTS_DIR

        target = getattr(args, "target", "") or DEFAULT_TARGET
        arch = arch_for(target, getattr(args, "arch", None))
        artifacts = ARTIFACTS_DIR / target / arch
        # Not for a mistyped target: it would leave a lock file.
        if artifacts.is_dir():
            held.enter_context(artifact_lock.using(artifacts))
    os_arts, image, kernel, kver, os_target, variant = _resolve_os_and_kernel(
        args, extra_nic_types
    )
    backend = whpx_create.backend_for(args)
    if backend:
        whpx_create.check_platform(os_arts.arch)
    if getattr(args, "timewarp", False):
        from .timewarp import check_platform

        try:
            check_platform(os_target, os_arts.arch)
        except RuntimeError as e:
            die(str(e))
    base_name = Path(image).name
    os_id = os_target

    disk_size = _parse_disk_size(getattr(args, "disk_size", None))
    if shared_owner is not None:
        # The partner's disks are the owner's; record their real size.
        disk_size = shared_owner.disk_size
    root_size = _parse_root_size(getattr(args, "root_size", None))
    _check_root_size_fits(root_size, image)

    if dry_run:
        # Everything above resolves and validates without writing: the
        # artifact lookup, the bounds checks and the TAP-collision scan
        # are all reads.  The first write is _allocate_and_persist_vm
        # below, which is also where the IP is claimed under a lock --
        # so the plan names the IP only when the user pinned one.
        _print_create_plan(
            args,
            exists=exists,
            tap=tap,
            mac=mac,
            image=image,
            kernel=kernel,
            kver=kver,
            os_target=os_target,
            variant=variant,
            extra_nic_types=extra_nic_types,
            disk_size=disk_size,
            root_size=root_size,
        )
        return

    if backend:
        whpx_create.prepare_host(os_arts.arch)

    wait = getattr(args, "wait", 0) or 0
    waited = _wait_for_disk(
        args, disk_size, 0 if shared_owner is not None else None, wait
    )
    if waited:
        args.wait = max(1, int(wait - waited))

    vm = _allocate_and_persist_vm(
        args,
        info_path,
        tap,
        mac,
        os_arts,
        image,
        kernel,
        kver,
        os_id,
        base_name,
        variant,
        extra_nic_types,
        disk_size,
        root_size,
    )
    held.close()
    # If anything from launch_qemu through _seed_kdump_boot raises or
    # die()s, we want to leave the user with a clean slate (no
    # half-created VM, no leaked overlay/.info/IP/TAP).  Wrap the
    # remaining steps and unwind via _destroy_vm_artifacts on failure.
    #
    # NOTE: deploy_ssh_key and _seed_kdump_boot run on a live VM, so
    # cmd_start can recover them later -- but if they die() we'd leave
    # the VM running with no obvious indication.  Catch SystemExit too
    # so we can re-raise after cleanup.
    try:
        _launch_and_wait(vm, passthrough_bdfs, getattr(args, "wait", 0))
    except BaseException:
        _rollback_launch_failure(vm)
        raise

    _print_create_report(vm, args)


def _wait_for_disk(
    args: argparse.Namespace,
    disk_size: int,
    data_disks: int | None,
    wait_seconds: int,
) -> float:
    """Refuse a new VM, or wait up to *wait_seconds* for room, while a
    filesystem its disks go on would keep less than the disk floor
    (disk_floor) once it and every machine admitted on the host have
    grown: its root overlay, and half of its data disks (*data_disks*,
    else --mdt-disks plus --ost-disks), or all of them preallocated.
    Admitted, the VM's room stays reserved while it runs (disk_reserve).
    The seconds spent waiting."""
    from . import disk_floor

    try:
        floor = disk_floor.floor_of(
            {"disk_floor": getattr(args, "disk_floor", None)}
        )
    except disk_floor.SizeError as e:
        die(f"--disk-floor: {e}")
    if data_disks is None:
        data_disks = int(getattr(args, "mdt_disks", 0) or 0) + int(
            getattr(args, "ost_disks", 0) or 0
        )
    nvme = sum(getattr(args, "nvme_sizes", None) or [])
    data = disk_floor.data_growth(
        data_disks * disk_size + nvme,
        bool(getattr(args, "disk_prealloc", None)),
    )
    room = whpx_create.disk_room(
        whpx_create.backend_for(args), lambda: {args.name: args.mem}
    )
    data_dir = Path(
        getattr(args, "disk_dir", "")
        or room.get("root_dir")
        or disk_floor.overlays_dir()
    )
    machine = disk_floor.new_machine(
        data_dir, disk_floor.ROOT_GROWTH, data, nodes=[args.name], **room
    )
    return disk_floor.wait_for_room(floor, machine, wait_seconds)


def _require_manageable(vm: VMInfo, verb: str) -> None:
    """Refuse cleanly when another user's VM is out of reach.

    On a shared host each user's VM files are theirs alone (the VM
    directories are sticky), so stopping or destroying someone else's VM
    needs root.  Starting it, or changing its root disk, cannot work even
    then: qemu would run as this user, who cannot write the owner's disks.

    A VM another session has claimed is refused outright (vm_claim), and
    so is a cluster node on another host: this host has neither its QEMU
    nor its disks, and "stopped" would be a lie.
    """
    if remote_host.host_of(vm):
        die(f"{vm.name} runs on {vm.remote_host}; {verb} it there")
    vm_claim.require(vm.name, verb)
    try:
        owner = vm.info_path.stat().st_uid
    except OSError:
        return
    if os.geteuid() in (0, owner) or not rootless.readiness().ok:
        return
    import pwd

    try:
        who = pwd.getpwuid(owner).pw_name
    except KeyError:
        who = str(owner)
    if verb in ("start", "snapshot", "restore"):
        die(f"{vm.name} belongs to {who}; {verb} it as {who}")
    try:
        sudo_prime(f"{vm.name} belongs to {who}; to {verb} it needs root")
    except SudoUnavailable:
        die(f"{vm.name} belongs to {who}; only {who} or root can {verb} it")


def _require_signalable(vm: VMInfo, verb: str) -> None:
    """Get root up front for a QEMU this user cannot signal.

    A VM started under sudo before the host was set up for unprivileged
    VMs keeps a root QEMU, and on such a host nothing else asks for sudo
    before kill_qemu needs it.  Asking here prompts once, from a
    terminal, and refuses cleanly where there is none.
    """
    if os.geteuid() == 0 or not is_running(vm):
        return
    try:
        os.kill(vm.pid, 0)
        return
    except PermissionError:
        pass
    except OSError:
        return
    try:
        sudo_prime(f"{vm.name}'s QEMU (pid {vm.pid}) runs as root")
    except SudoUnavailable:
        die(
            f"{vm.name}'s QEMU (pid {vm.pid}) runs as root and sudo is "
            f"unavailable here; run `sudo ltvm {verb} {vm.name}` in a "
            f"terminal"
        )


@contextmanager
def _in_hand(names: list[str], doing: str) -> Iterator[None]:
    """Hold *names*' deploy locks, so no snapshot, restore or deploy
    has the VMs in hand while *doing* runs; die naming a busy one."""
    try:
        with vm_claim.deploy_locks(names, doing=doing):
            yield
    except vm_claim.DeployInProgress as e:
        die(str(e))


def _down(vm: VMInfo) -> bool:
    """Is there something for a start to do: no QEMU, or one that is
    powered off?"""
    return not is_running(vm) or vm_power.is_off(vm)


def is_down(name: str) -> bool:
    """Is there a VM *name*, which a start would boot?"""
    try:
        return _down(VMInfo.load(name))
    except (VMNotFound, ValueError):
        return False


def cmd_start(args: argparse.Namespace) -> None:
    _start(
        args.names,
        getattr(args, "wait", 0),
        together=getattr(args, "together", False),
    )


def _start(names: list[str], wait: int, *, together: bool = False) -> set[str]:
    """Start those of the VMs *names* that do not run; the names of those
    it started.  *together*: a cluster's nodes, which start together or
    not at all."""
    vms = []
    for name in names:
        _validate_vm_name_for_lookup(name)
        vm = VMInfo.load(name)
        _require_manageable(vm, "start")
        vms.append(vm)
    # One already running is left to run whatever holds it: a start
    # finds nothing to do there, even if it goes down meanwhile.
    down = [vm.name for vm in vms if _down(vm)]
    with _in_hand(down, "start"):
        vms = [_recheck(vm, "start") if vm.name in down else vm for vm in vms]
        ours = [vm for vm in vms if vm.name in down]
        with room_for(ours if together else [], wait):
            return _start_vms(vms, wait, leave=set(names) - set(down))


def _recheck(vm: VMInfo, verb: str) -> VMInfo:
    """*vm*, now in hand, as whoever had it until now left it."""
    vm = _refuse_destroyed(vm)
    _require_manageable(vm, verb)
    return vm


def _start_vms(
    vms: list[VMInfo],
    wait: int,
    kept: Collection[str] = (),
    leave: Collection[str] = (),
) -> set[str]:
    """Start those of *vms* that do not run, but for *leave*; the names
    of those it started.  The caller has them in hand, and holds the room
    of the *kept* ones (keep_room).

    The one place where an existing VM's QEMU is launched, but for memory
    snapshots (mem_snapshot), which load its RAM as well.
    """
    started = set()
    for vm in vms:
        name = vm.name
        # Short-circuit when already running: launch_qemu also detects
        # this and prints "already running" to stderr, but the
        # subsequent provision/seed/"started" calls here would still
        # run, producing a contradictory "already running ... started"
        # log.  Gate the whole post-launch sequence on a real launch.
        if name in leave or not _down(vm):
            print(f"{name}: already running")
            continue
        if is_running(vm):
            vm_power.on(vm)
        else:
            launch_qemu(vm, wait_seconds=wait, kept=name in kept)
        _finish_boot(vm, register_first=True)
        print(f"started {name}")
        started.add(name)
    of = _clusters()
    power_api.refresh(sorted({of[vm.name] for vm in vms if vm.name in of}))
    return started


class _Unfit(CommandError):
    """An error after which the VM must not boot: it is gone, or its
    record does not match its root disk."""


@contextmanager
def _while_stopped(
    vm: VMInfo, reason: str, done: str, *, boot: bool = False, wait: int = 0
) -> Iterator[None]:
    """Stop *vm* while the block changes its root disk, and start it again
    after: a VM that ran even when the block fails, any other with *boot*,
    if it succeeds.  *done* says in an error what the block did.

    The caller has the VM in hand.  A VM that runs keeps its room on the
    host while it is stopped, so a host that fills up meanwhile does not
    leave it down.  One that is to boot gets its room before the block, and
    so does a fork, which shares no RAM with its template after it.
    """
    from .cli.util import died_as_error

    fork = bool(vm.fork_mb) and is_running(vm)
    with (
        keep_room([vm]) as kept,
        room_for([vm] if boot or fork else [], wait, kind="", restart=fork),
    ):
        up = is_running(vm)
        # An error does not boot one that is powered off.
        ran = up and not vm_power.is_off(vm)
        failed: BaseException | None = None
        try:
            with died_as_error():
                if up:
                    print(f"stopping {vm.name} {reason}...")
                    _sync_guests([vm])
                    kill_qemu(vm)
                # It may have waited for room, or for the guest's sync.
                _refuse_destroyed(vm)
                yield
        except BaseException as e:
            failed = e
        if (failed is None and (ran or boot)) or (
            ran and not isinstance(failed, _Unfit) and not is_running(vm)
        ):
            print(f"{'restarting' if ran else 'starting'} {vm.name}...")
            try:
                with died_as_error():
                    _refuse_destroyed(vm)
                    _start_vms([vm], wait, kept)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                why = f"{vm.name} did not start{' again' if ran else ''}: {e}"
                code = getattr(e, "exit_code", EXIT_ERROR)
                if failed is None:
                    raise CommandError(f"{done}, but {why}", code) from e
                if isinstance(failed, Exception):
                    why = f"{failed}; its root disk is unchanged, and {why}"
                    raise CommandError(why, code) from e
                print(f"error: {why}", file=sys.stderr)
        if failed is not None:
            raise failed


def _refuse_destroyed(vm: VMInfo) -> VMInfo:
    """*vm* as its record is now, or an error if it is gone: a destroy does
    not wait for whoever has the VM in hand, and a new one may have its
    name by now."""
    with suppress(VMNotFound):
        now = VMInfo.load(vm.name)
        # Only a create by another program gives a creation ID.
        if (now.creation_id, now.created) == (vm.creation_id, vm.created):
            return now
    raise _Unfit(f"{vm.name} was destroyed meanwhile")


# Root's filesystem only (syncfs): a whole-system sync on a Lustre
# client whose servers are already gone would wait out the timeout.
GUEST_SYNC_COMMAND = "sync -f /"
GUEST_SYNC_TIMEOUT = 30


def _sync_guest(vm: VMInfo) -> str:
    """Flush the guest's root filesystem; "" or why it could not."""
    try:
        r = run_ssh(vm.ssh_host, GUEST_SYNC_COMMAND, timeout=GUEST_SYNC_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"no answer in {GUEST_SYNC_TIMEOUT}s"
    except OSError as e:
        return str(e)
    if r.returncode != 0:
        return f"rc={r.returncode}: {(r.stderr or '').strip()}"
    return ""


def _sync_guests(vms: list[VMInfo]) -> None:
    """Flush every running guest's writes before its power is cut.

    kill_qemu ends QEMU, which flushes its own disk caches but not the
    guest's page cache: files written just before a stop came back
    empty or missing after the next start.  Best effort, in parallel; a
    guest that cannot be reached is stopped anyway, with a warning.
    """
    from concurrent.futures import ThreadPoolExecutor

    live = [vm for vm in vms if is_running(vm) and not vm_power.is_off(vm)]
    if not live:
        return
    with ThreadPoolExecutor(max_workers=len(live)) as pool:
        errors = list(pool.map(_sync_guest, live))
    for vm, err in zip(live, errors):
        if err:
            print(
                f"warning: could not sync {vm.name} before stopping it "
                f"({err}); writes it had not flushed are lost",
                file=sys.stderr,
            )


def cmd_stop(args: argparse.Namespace) -> None:
    vms: list[VMInfo] = []
    for name in args.names:
        _validate_vm_name_for_lookup(name)
        try:
            vm = VMInfo.load(name)
        except VMNotFound:
            # Match cmd_destroy: stopping a VM that doesn't exist is
            # a no-op, not a traceback.
            print(f"stop: {name} not found")
            continue
        _require_manageable(vm, "stop")
        _require_signalable(vm, "stop")
        vms.append(vm)
    with _in_hand([vm.name for vm in vms], "stop"):
        if not getattr(args, "force", False):
            _sync_guests(vms)
        for vm in vms:
            kill_qemu(vm)
            print(f"stopped {vm.name}")


def _destroy_vm_artifacts(name: str) -> None:
    """Remove on-disk artifacts (overlay, disks, sockets) for a VM.

    Caller is responsible for killing QEMU and unregistering DNS;
    this only handles the filesystem cleanup so it can be reused
    by both cmd_destroy and the cmd_create rollback path.

    Disk images themselves were chowned to the invoking user at
    creation time so a plain unlink() works -- but their containing
    dirs (OVERLAYS, SOCKETS) live inside root-owned VM_DIR and
    only root has write+exec on them, so unlink fails with EACCES
    for the user.  Fall back to ``sudo rm -f`` on PermissionError.
    """
    _validate_vm_name_for_lookup(name)
    overlay = OVERLAYS / f"{name}.qcow2"
    targets = [overlay, *_disk_dir_files(OVERLAYS, name)]
    # Disks made with --disk-dir are found through the .info file, so
    # read it before it goes.
    try:
        vm = VMInfo.load(name)
    except (VMNotFound, ValueError, OSError):
        vm = None
    if vm is not None and vm.disk_dir and vm.disk_dir_path != OVERLAYS:
        targets += _disk_dir_files(vm.disk_dir_path, name)
    targets += whpx_create.artifacts(vm, name)
    for ext in (
        "qmp",
        "watch.qmp",
        "pid",
        "info",
        "log",
        "identity",
        "hostkey",
    ):
        targets.append(SOCKETS / f"{name}.{ext}")
    # The host's crash dumps go with the VM, as /var/crash in its disk did.
    host_dump.remove_all(name)
    targets.append(SOCKETS / f".{name}.info.lock")
    targets.append(SOCKETS / f".{name}.launch.lock")

    sudo_fallback: list[Path] = []
    for f in targets:
        try:
            f.unlink(missing_ok=True)
        except PermissionError:
            sudo_fallback.append(f)
    if sudo_fallback:
        sudo_run(
            ["rm", "-f", *(str(f) for f in sudo_fallback)],
            check=False,
            quiet=True,
        )
    if vm is not None:
        bridge_addresses.release(vm.info_path, bridge_addresses.vm_ips(vm))
    from . import mem_snapshot

    mem_snapshot.remove_scope(mem_snapshot.VM, name)
    whpx_create.prune_after_destroy(vm)


_DISK_IMAGE_SUFFIX = r"-(?:disk|nvme)\d+"


def _disk_dir_files(directory: Path, name: str | None = None) -> list[Path]:
    """The ltvm MDT/OST and NVMe disk images in a directory.

    Match exact names since --disk-dir may hold other files.
    """
    pattern = re.compile(
        rf"{re.escape(name) if name else '.+'}{_DISK_IMAGE_SUFFIX}\.img"
    )
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    return [
        f
        for f in entries
        if pattern.fullmatch(f.name) and (f.is_symlink() or f.is_file())
    ]


def _refuse_orphaned_partners(names: list[str]) -> None:
    """Refuse to destroy a VM whose disks a partner that stays still uses.

    The partner's QEMU would go on writing to unlinked images, and the
    data would be gone when it exits.  Destroying both together is fine.
    """
    going = set(names)
    for other in VMInfo.all_names():
        if other in going:
            continue
        try:
            owner = VMInfo.load(other).disks_from
        except (VMNotFound, ValueError):
            continue
        if owner in going:
            die(
                f"destroy {owner}: {other!r} uses its disks (--disks-from); "
                f"destroy both together: ltvm destroy {owner} {other}"
            )


def cmd_destroy(args: argparse.Namespace) -> None:
    # Takes no deploy lock, on purpose: whatever hangs while it has the VM
    # in hand, cleaning up must work.  So whoever holds the lock checks
    # that the VM is still there before it starts it or writes its record
    # (_refuse_destroyed).
    creation_id = getattr(args, "if_creation_id", None)
    if creation_id:
        if len(args.names) != 1:
            die("expected a single node for cluster rollback")
        args.drop_cluster_records = False
    else:
        _refuse_orphaned_partners(args.names)
    for name in args.names:
        _validate_vm_name_for_lookup(name)
        existed = (SOCKETS / f"{name}.info").exists()
        passthrough_rebinds: dict[str, str] = {}
        keep_name = False
        ip: str | None = None
        try:
            vm = VMInfo.load(name)
            if creation_id:
                if vm.creation_id != str(creation_id):
                    return
                _refuse_orphaned_partners(args.names)
            ip = vm.ip
            _require_manageable(vm, "destroy")
            _require_signalable(vm, "destroy")
            # Capture before kill so we still know what to rebind even
            # if the QMP socket is gone or kill_qemu raises partway.
            passthrough_rebinds = dict(vm.passthrough_drivers)
            keep_name = bool(vm.fork_ram)
            kill_qemu(vm)
        except VMNotFound:
            if creation_id:
                return
            # The name may be that of a VM in another VM directory.
            keep_name = name in bridge_addresses.running_nics().values()

        # Rebind any passthrough devices to their original drivers
        # BEFORE clearing .info so a mid-destroy interruption can still
        # be diagnosed (.info holds the BDF -> from-driver map).  Run
        # in finally so a kill_qemu exception above doesn't strand a
        # vfio-bound device.
        if passthrough_rebinds:
            from ltvm_pkg import vfio as _vfio

            for bdf, drv in passthrough_rebinds.items():
                if not drv:
                    continue
                try:
                    _vfio.rebind(bdf, drv)
                except Exception as e:
                    print(
                        f"destroy {name}: rebind {bdf} -> {drv} failed: {e}",
                        file=sys.stderr,
                    )

        # Wrap artifact teardown in try/finally so a SIGINT (Ctrl-C)
        # between artifact cleanup and DNS cleanup still removes the
        # /etc/hosts entry -- otherwise the next `ltvm create <name>`
        # sees a stale host mapping.
        try:
            _destroy_vm_artifacts(name)
        finally:
            if not keep_name:
                unregister_ssh_name(name, ip)
        if existed:
            vm_claim.forget(name)
        # Match cmd_stop's "{name} not found" wording so a typo like
        # `ltvm destroy co1-signle` doesn't silently claim success.
        if existed:
            print(f"destroyed {name}")
        else:
            print(f"destroy: {name} not found")
    # A cluster whose nodes were destroyed one by one would otherwise
    # keep its record, and `cluster create` of the same name refuses.
    if getattr(args, "drop_cluster_records", True):
        drop_orphan_clusters(set(args.names))


def drop_orphan_clusters(members: set[str]) -> None:
    """Forget the clusters that list any of *members*, if all their VMs
    are gone.  A record that cannot be read is left for `ltvm doctor` to
    report."""
    for cname in ClusterInfo.all_names():
        try:
            cluster = ClusterInfo.load(cname)
            names = {n.name for n in cluster.get_nodes()}
        except (ClusterNotFound, RuntimeError, ValueError):
            continue
        if names & members and cluster.orphaned() and forget_if_gone(cname):
            print(f"removed cluster record {cname}: all its VMs are gone")


def forget_if_gone(name: str) -> bool:
    """Forget cluster *name* if all its VMs are gone.  Looks again under
    the lock that `cluster create` records a cluster under: there may be a
    new one of the name by now."""
    with VMInfo(name, "")._info_lock():
        try:
            cluster = ClusterInfo.load(name)
        except ClusterNotFound:
            return False
        if len(cluster.missing()) != len(cluster.nodes):
            return False
        forget_cluster(name)
    return True


def forget_cluster(name: str) -> None:
    """Remove all that this host keeps about cluster *name*, whose VMs are
    gone: its record, its memory snapshots, and its power service's port.
    The caller holds its lock (forget_if_gone).

    Nothing else removes a .cluster file: a new cluster of the name would
    be offered the snapshots of this one.  RuntimeError if the record stays.
    """
    from . import mem_snapshot

    ok, err = _doctor_unlink(ClusterInfo(name, []).path)
    if not ok:
        raise RuntimeError(f"cannot remove the record of cluster {name}: {err}")
    vm = VMInfo(name, "")
    if not vm.info_path.exists():  # else the lock is also that VM's
        _doctor_unlink(vm._lock_path)
    mem_snapshot.remove_scope(mem_snapshot.CLUSTER, name)
    power_api.forget(name)


def cmd_llmount(args: argparse.Namespace) -> None:
    from .cli.util import _stdout_to_stderr

    # cli.py parser positional is 'vm'; older call sites used 'name'
    name = getattr(args, "vm", None) or args.name
    use_json = bool(getattr(args, "json", False))
    with _stdout_to_stderr(use_json):
        rc = _llmount(args, name, use_json)
    if use_json:
        action = "unmount" if getattr(args, "cleanup", False) else "mount"
        print(json.dumps({"vm": name, "action": action, "rc": rc}))
    sys.exit(rc)


def _llmount(args: argparse.Namespace, name: str, use_json: bool) -> int:
    from .cli.util import _claim_error, _emit_error

    timeout = getattr(args, "timeout", 300)
    cleanup = getattr(args, "cleanup", False)

    try:
        vm = VMInfo.load(name)
    except VMNotFound:
        sys.exit(
            _emit_error(f"VM '{name}' not found", use_json, code=EXIT_NOT_FOUND)
        )
    err = _claim_error([name], "unmount" if cleanup else "mount", use_json)
    if err is not None:
        sys.exit(err)

    if not remote_host.host_of(vm) and not is_running(vm):
        sys.exit(
            _emit_error(
                f"VM '{name}' not running", use_json, code=EXIT_UNREACHABLE
            )
        )

    # Debian targets put Lustre under /usr/lib, RHEL under /usr/lib64.
    # Resolve from the VM's recorded os_id; fall back to rhel with a
    # warning if the target config is missing/broken.
    os_family = _os_family_for_vm(vm, "libdir")
    libdir = lustre_libdir(os_family)

    if cleanup:
        command = (
            f"{UNMOUNT_CLIENTS}; "
            f"cd {libdir}/tests && LUSTRE={libdir} bash llmountcleanup.sh"
            " && lustre_rmmod"
        )
    else:
        # Image-baked Lustre doesn't know the VM's virtio-disk topology,
        # so point MDSDEV*/OSTDEV* at the real block devices before the
        # test harness falls back to loopback files in /tmp.
        try:
            configure_test_disks(
                vm.ssh_host,
                vm.mdt_disks,
                vm.ost_disks,
                disk_size_bytes=vm.disk_size,
                os_family=os_family,
                pi_vm=vm if vm.ost_pi else None,
            )
            if uses_own_lnet(vm):
                configure_single_lnet(vm.ssh_host, os_family=os_family)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            sys.exit(_emit_error(str(e), use_json))
        # The cleanup deploy-lustre --mount runs: llmount.sh alone cannot
        # reformat disks a mounted Lustre's dm-flakey maps still hold.
        command = (
            f"( {premount_cleanup_script(libdir)} ) >/dev/null 2>&1;"
            f" cd {libdir}/tests && LUSTRE={libdir} bash llmount.sh"
        )

    try:
        r = run_ssh(vm.ssh_host, command, timeout=timeout, stream=sys.stdout)
    except subprocess.TimeoutExpired:
        sys.exit(
            _emit_error(
                f"timeout after {timeout}s", use_json, code=EXIT_TIMEOUT
            )
        )
    if not cleanup and r.returncode == 0 and vm.ost_pi:
        from . import nvme_pi

        try:
            print(nvme_pi.verify_mount(vm.ssh_host, libdir))
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            sys.exit(_emit_error(str(e), use_json))
    if not cleanup and r.returncode == 0:
        from .deploy import drop_page_cache

        drop_page_cache({name: vm.ssh_host})
    return r.returncode


# ── info + observability ─────────────────────────────────


def _rss_mb(pid: int) -> int | None:
    """Resident memory of a running QEMU, in MiB, or None if unknown.

    The launch budget deliberately counts the configured size (a VM
    that has not touched its pages yet still will), but for reading a
    list of VMs the difference is the useful part: which of these is
    actually using the host's memory.
    """
    return mem_packing.resident_mb(pid)


def _vm_rss_mb(vm: VMInfo) -> int | None:
    """_rss_mb for *vm*.  A whpx guest's pid is a stub; its memory is
    its Windows process's working set."""
    return whpx.working_set_mb(vm) if vm.backend else _rss_mb(vm.pid)


def _host_total_mem_mb() -> int:
    if is_macos():
        try:
            r = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                check=True,
            )
            return int(r.stdout.strip()) // (1024 * 1024)
        except (OSError, subprocess.CalledProcessError, ValueError):
            return 0
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def _claim_field(c: dict[str, Any] | None) -> str:
    """` claimed=<owner>` for `ltvm list`; stale claims are marked."""
    if not c:
        return ""
    return f" claimed={c['owner']}{'' if c['live'] else '(stale)'}"


def _cluster_rows() -> list[dict[str, Any]]:
    """Every readable cluster record, for `ltvm list`.

    An unreadable record is left out with a warning; `ltvm doctor`
    reports it.
    """
    rows: list[dict[str, Any]] = []
    for cname in ClusterInfo.all_names():
        try:
            cluster = ClusterInfo.load(cname)
            members = [n.name for n in cluster.get_nodes()]
        except ClusterNotFound:
            continue
        except (RuntimeError, ValueError) as exc:
            print(
                f"warning: cluster {cname}: unreadable state ({exc})",
                file=sys.stderr,
            )
            continue
        rows.append(
            {
                "name": cluster.name,
                "owner_id": cluster.owner_id,
                "members": members,
            }
        )
    return rows


def cmd_list(args: argparse.Namespace) -> None:
    # What create and start admit against, which in a container is its
    # cgroup's memory.max rather than the host's RAM.
    budget = host_memory.guest_memory_budget()
    # Counted against the budget like a VM (admission.running_vm_memory).
    podman = host_memory.podman_machine_memory()
    overcommit = budget.overcommit if budget else 1.0
    total_vcpus = 0
    total_mem = 0
    total_rss = 0
    windows = whpx_report.Totals()
    running_count = 0
    stopped_count = 0
    entries: list[dict[str, Any]] = []
    paused_vms: list[tuple[VMInfo, str]] = []
    claims = vm_claim.all_claims()

    for name in VMInfo.all_names():
        try:
            vm = VMInfo.load(name)
        except VMNotFound:
            # Race: .info file disappeared between all_names() and load().
            # Skip this entry rather than crashing.
            continue
        except ValueError as exc:
            # Corrupt int field.  VMInfo.load fails loud by design, but
            # `ltvm list` is how a user *finds out* something is wrong;
            # aborting the whole listing on one damaged file hides every
            # healthy VM behind a traceback.  Report the casualty in
            # place instead.  (Named `exc`, not `e`: the render loop
            # below binds `e`, and Python deletes an except-name at
            # block exit.)
            print(
                f"warning: {name}: unreadable VM state ({exc})",
                file=sys.stderr,
            )
            entries.append(
                {"name": name, "status": "corrupt", "error": str(exc)}
            )
            continue
        status = "running" if is_running(vm) else "stopped"
        # QEMU keeps the process when it pauses a guest (a full disk
        # under it), so ask QEMU itself.
        state = run_state(vm) if status == "running" else None
        paused = state if state and state != "running" else None
        if paused == vm_power.OFF:
            paused = "off"
        elif paused:
            paused_vms.append((vm, paused))

        rss = _vm_rss_mb(vm) if status == "running" else None
        windows.add(vm, rss, running=status == "running")
        if status == "running":
            running_count += 1
            total_vcpus += vm.vcpus
            if not vm.backend:
                total_mem += host_memory.charged_mb(
                    vm.mem, vm.unmerged_ram, overcommit
                )
                total_rss += rss or 0
        else:
            stopped_count += 1

        disk_mb = "-"
        if vm.overlay_path.exists():
            disk_mb = f"{vm.overlay_path.stat().st_size // 1048576}M"

        entries.append(
            {
                "name": vm.name,
                "ip": vm.ip,
                "status": status,
                # QEMU's run state when it has paused the guest
                # ("io-error", "paused", ...); None when running or unknown
                "paused": paused,
                "pid": vm.pid,
                "vcpus": vm.vcpus,
                "backend": whpx_create.name_of(vm.backend),
                "mem": vm.mem,
                "mem_rss_mb": rss,
                "no_ksm": vm.no_ksm,
                "pin": vm.pin,
                "page_reporting": vm.page_reporting,
                "guest_reclaim": vm.guest_reclaim,
                "init_on_free": vm.init_on_free,
                "kdump": vm.kdump,
                # held only while QEMU runs
                "pin_cpus": vm.pin_cpus if status == "running" else "",
                "l3_bind": vm.l3_bind,
                "l3_cpus": vm.l3_cpus if status == "running" else "",
                "mdt_disks": vm.mdt_disks,
                "ost_disks": vm.ost_disks,
                "nvme_sizes": vm.nvme_sizes,
                "ost_pi": vm.ost_pi,
                # QEMU cache mode of the root overlay and NVMe disks,
                # and of the data disks (none when shared)
                "disk_cache": {
                    "root": vm.cache_mode,
                    "data": vm.data_cache_mode,
                },
                "disk": disk_mb,
                "root_size_mb": vm.root_size // 1048576,
                "created": vm.created,
                "last_boot": vm.last_boot,
                "last_deploy": vm.last_deploy,
                "build_path": vm.build_path,
                "kver": vm.kver,
                "os_id": vm.os_id,
                "creator": vm.creator,
                "owner_id": vm.owner_id,
                "claim": claims[vm.name].to_json()
                if vm.name in claims
                else None,
            }
        )

    clusters = _cluster_rows()
    member_of = {m: c["name"] for c in clusters for m in c["members"]}
    for e in entries:
        e["cluster"] = member_of.get(e["name"])

    host_cpus = os.cpu_count() or 1
    host_mem_mb = _host_total_mem_mb()
    mem_limit_mb = budget.limit_mb if budget else host_mem_mb
    podman_mb = sum(mb for _, mb in podman) if budget else 0
    mem_free_mb = mem_limit_mb - total_mem - podman_mb
    mem_max_mb = budget.budget_mb if budget else host_mem_mb
    if (
        budget
        and budget.packing
        and admission.macos_fixed(budget.packing, None)
    ):
        # What a VM made by hand is held to; a suite queue's are not
        # counted against it.
        mem_limit_mb, counted = admission.fixed_count(budget)
        mem_free_mb = mem_limit_mb - sum(mb for _, mb in counted)
        mem_max_mb = mem_limit_mb

    remote = []
    for name in VMInfo.remote_names():
        with suppress(VMNotFound, ValueError):
            remote.append(VMInfo.load(name))

    if args.json:
        print(
            json.dumps(
                {
                    "vms": entries,
                    "clusters": clusters,
                    "totals": {
                        "running": running_count,
                        "stopped": stopped_count,
                        "vcpus_used": total_vcpus,
                        "vcpus_available": host_cpus,
                        "mem_used_mb": total_mem,
                        "mem_rss_mb": total_rss,
                        # The running VMs may commit this much in all;
                        # mem_free_mb of it is left for new ones.
                        "mem_available_mb": mem_limit_mb,
                        "mem_free_mb": max(0, mem_free_mb),
                        "mem_podman_mb": podman_mb,
                        "mem_per_vm_max_mb": mem_max_mb,
                        "mem_budget": budget.describe() if budget else "",
                        "mem_host_mb": host_mem_mb,
                        **windows.as_json(),
                    },
                    # Cluster nodes this host drives on others; what
                    # they use is not in the totals.
                    "remote": [
                        {"name": vm.name, "host": vm.remote_host}
                        for vm in remote
                    ],
                }
            )
        )
    else:
        for vm in remote:
            print(f"{vm.name} runs on {vm.remote_host}")
        if not entries:
            print("(no VMs here)" if remote else "(no VMs)")
            return
        for e in entries:
            if e["status"] == "corrupt":
                print(
                    f"{e['name']:<20} {'-':<18} {'corrupt':<8} "
                    f"(unreadable state: {e['error']})"
                )
                continue
            disks = ""
            if e["mdt_disks"] + e["ost_disks"] > 0:
                disks = f"mdt={e['mdt_disks']} ost={e['ost_disks']}"
            if e["nvme_sizes"]:
                disks = f"{disks} nvme={nvme_summary(e['nvme_sizes'])}".lstrip()
            if e["ost_pi"]:
                disks = f"{disks} OST PI={e['ost_pi']}"
            deploy = _ago(e["last_deploy"]) if e["last_deploy"] else "-"
            boot = _ago(e["last_boot"]) if e["last_boot"] else "-"
            os_id = e.get("os_id") or "-"
            # `by=` shows who created the VM (SUDO_USER at create time);
            # legacy VMs from before this field existed show `by=-`.
            creator = e.get("creator") or "-"
            owner_id = e.get("owner_id") or "-"
            # Running VMs show what they are actually holding against
            # what they were given; stopped ones have only the latter.
            mem = (
                f"{e['mem_rss_mb']}/{e['mem']}M"
                if e.get("mem_rss_mb") is not None
                else f"{e['mem']}M"
            )
            cluster = f" cluster={e['cluster']}" if e["cluster"] else ""
            shown = e.get("paused") or e["status"]
            if e.get("backend") == whpx.BACKEND:
                cluster += " whpx"
            elif e.get("no_ksm"):
                cluster += " no-ksm"
            if e.get("pin_cpus"):
                cluster += f" pinned={e['pin_cpus']}"
            if e.get("l3_cpus"):
                cluster += f" l3={e['l3_cpus']}"
            print(
                f"{e['name']:<20} {e['ip']:<18} {shown:<8} "
                f"{os_id:<8} {disks:<14} mem={mem:<12} "
                f"boot={boot:<10} deploy={deploy:<10} by={creator} "
                f"owner={owner_id}{_claim_field(e.get('claim'))}{cluster}"
            )
        print("---")
        print(
            f"{running_count} running, {stopped_count} stopped | "
            f"vcpus: {total_vcpus}/{host_cpus} | "
            f"{'WSL ' if windows.vms else ''}mem: {total_mem}M/{mem_limit_mb}M committed"
            f"{f' ({total_rss}M resident)' if total_rss else ''}"
            f"{f' + {podman_mb}M podman machine' if podman_mb else ''}"
            f"{f' | budget: {budget.describe()}' if budget else ''}"
        )
        windows.print_line()
        for vm, state in paused_vms:
            print(f"warning: {paused_hint(vm, state)}", file=sys.stderr)


def cmd_console_log(args: argparse.Namespace) -> None:
    vm = VMInfo.load(args.name)
    # lines[-0:] is lines[0:] -- the whole file -- so --lines 0 dumped
    # a long-lived VM's entire serial log instead of nothing.
    if args.lines < 0:
        die(f"--lines must be >= 0, got {args.lines}")

    follow = getattr(args, "follow", False)
    if not vm.log_path.exists():
        if not follow:
            die(f"no log for VM '{args.name}'")
        # Following a VM that has not booted yet is a reasonable thing
        # to ask for -- start the follow and wait for the file.
        print(
            f"waiting for {vm.log_path} (VM not started yet)",
            file=sys.stderr,
        )

    # Bytes, not read_text(): a serial console emits whatever the guest
    # puts on it, and a stray non-UTF-8 byte made this command fail with
    # a UnicodeDecodeError instead of showing the log.  Following makes
    # that near-certain, since a read can land mid-character.
    if not follow:
        raw = vm.log_path.read_bytes()
        for line in _tail_lines(raw, args.lines):
            sys.stdout.buffer.write(line + b"\n")
        sys.stdout.buffer.flush()
        note = _earlier_boots_note(raw, args.lines)
        if note:
            print(note, file=sys.stderr)
        return

    _follow_console_log(vm, args.lines)


_BOOT_BANNER = b"Linux version "
_PANIC_MARKERS = (b"Kernel panic", b"LBUG", b"BUG: ", b"Oops: ")


def _earlier_boots_note(raw: bytes, shown: int) -> str:
    """Say so when the log holds boots the tail did not reach.

    A panic that kdump rebooted out of stays in the same QEMU's log, a
    whole boot above the 50 lines shown, and was found only by reading
    the file by hand.
    """
    lines = raw.splitlines()
    starts = [i for i, ln in enumerate(lines) if _BOOT_BANNER in ln]
    first_shown = max(0, len(lines) - shown)
    if len(starts) < 2 or starts[-1] <= 0 or first_shown <= starts[0]:
        return ""
    earlier = lines[: starts[-1]]
    hits = [
        (i + 1, ln)
        for i, ln in enumerate(earlier)
        if any(m in ln for m in _PANIC_MARKERS)
    ]
    note = (
        f"note: this log holds {len(starts)} boots since QEMU started; the "
        f"last began at line {starts[-1] + 1} of {len(lines)}"
    )
    if hits:
        n, text = hits[0]
        note += (
            f"\n  an earlier boot logged at line {n}: "
            f"{text.decode(errors='replace').strip()[:160]}"
        )
    return note + f"\n  --lines {len(lines)} shows them all"


def _tail_lines(raw: bytes, count: int) -> list[bytes]:
    """The last *count* lines of *raw*, or none when count is 0."""
    if count <= 0:
        return []
    return raw.splitlines()[-count:]


# How long to wait between reads while following.  Short enough that
# output feels live, long enough that a quiet VM costs nothing.
_FOLLOW_POLL_SECONDS = 0.25


def _follow_console_log(vm: VMInfo, lines: int, *, _once: bool = False) -> None:
    """Stream the console log as it grows, like `tail -F`.

    Handles the VM rebooting underneath us, which is not an edge case
    here: QEMU's serial chardev opens the log without ``append=on`` (see
    qemu_run), so every boot truncates it.  A follower that only ever
    read forward would sit past the new end-of-file and print nothing
    more for the rest of the VM's life -- silently, which is the worst
    way to get this wrong.  Both truncation and outright replacement are
    detected, and the stream picks up from the start of the new log.

    Ctrl-C is the documented way to stop, so it returns quietly rather
    than reporting an abort.
    """
    path = vm.log_path
    out = sys.stdout.buffer
    fh = None
    anchor = b""
    try:
        while True:
            if fh is None:
                try:
                    fh = open(path, "rb")
                except FileNotFoundError:
                    if _once:
                        return
                    time.sleep(_FOLLOW_POLL_SECONDS)
                    continue
                anchor = _read_anchor(fh)
                # First open prints the requested tail; a reopen after a
                # reboot starts from the top of the new log.
                if lines >= 0:
                    for line in _tail_lines(fh.read(), lines):
                        out.write(line + b"\n")
                    out.flush()
                    lines = -1  # only the first open gets a tail
                else:
                    fh.seek(0)

            # Checked before the read, not after an empty one: the log
            # can be replaced while we are sleeping, and reading first
            # would emit whatever happens to sit at our stale offset --
            # a fragment of a line whose start we never showed -- before
            # noticing.  A stat plus a short pread per iteration is
            # nothing next to the sleep.
            if _rotated(path, fh, anchor):
                print(
                    f"--- {vm.name}: log truncated (VM rebooted), "
                    f"following the new one ---",
                    file=sys.stderr,
                    flush=True,
                )
                fh.close()
                fh = None
                continue

            chunk = fh.read()
            if chunk:
                out.write(chunk)
                out.flush()
                # The head can only be fingerprinted once there is one;
                # a log that was empty at open gets its anchor here.
                if not anchor:
                    anchor = _read_anchor(fh)
                continue

            if _once:
                return
            time.sleep(_FOLLOW_POLL_SECONDS)
    except KeyboardInterrupt:
        return
    finally:
        if fh is not None:
            fh.close()


# How much of the log's head to remember as a rotation fingerprint.
# Enough to differ between two boots, small enough that re-reading it on
# every idle poll costs nothing.
_ANCHOR_BYTES = 256


def _read_anchor(fh: Any) -> bytes:
    """The first bytes of the open log, without moving its position."""
    try:
        return os.pread(fh.fileno(), _ANCHOR_BYTES, 0)
    except OSError:
        return b""


def _rotated(path: Path, fh: Any, anchor: bytes = b"") -> bool:
    """Has *path* been truncated or replaced since *fh* was opened?

    Three signals, because no one of them is sufficient:

    * a different inode -- something unlinked and recreated the log,
      leaving our descriptor on a file nobody will write to again;
    * a size below our read position -- the ordinary reboot, caught on
      the next poll while the new log is still short;
    * a changed *head* -- the same reboot when the new log has already
      grown past where we had read to. Size alone misses that: truncate
      a 11-byte log and write 12 bytes and the size only went up, so a
      size check reads forward from the stale offset and emits the tail
      of a line it never showed the start of. One poll interval is
      usually too short for a booting VM to outrun the old offset, but
      "usually" is doing real work there, and a previous boot that only
      logged a few hundred bytes makes it likely rather than rare.

    What remains uncaught: a truncation that, within a single poll,
    both outgrows the old offset *and* reproduces the first
    ``_ANCHOR_BYTES`` exactly. Two boots of one kernel do print the same
    banner, so that is not impossible -- it just needs the whole race to
    land inside 0.25s as well.
    """
    try:
        on_disk = os.stat(path)
    except OSError:
        return False
    try:
        ours = os.fstat(fh.fileno())
    except OSError:
        return False
    if on_disk.st_ino != ours.st_ino or on_disk.st_dev != ours.st_dev:
        return True
    if on_disk.st_size < fh.tell():
        return True
    if not anchor:
        return False
    # Compared as a prefix, not for equality: the log is usually shorter
    # than _ANCHOR_BYTES when it is first opened, so the anchor is the
    # whole file -- and then every append would "change" it and look
    # like a rotation.  Appending never alters a prefix, truncating
    # almost always does.
    return _read_anchor(fh)[: len(anchor)] != anchor


# ── nmi ──────────────────────────────────────────────────


def _qmp_nmi(qmp_path: Path) -> None:
    """Send inject-nmi via QMP Unix socket."""
    qmp_execute(qmp_path, "inject-nmi")


def run_state(vm: VMInfo) -> str | None:
    """QEMU's run state for a running VM ("running", "io-error", ...).

    None when it cannot be asked: another user's QMP socket, or a QEMU
    that does not answer in time.  A guest QEMU paused shows as running
    to is_running(), which only looks at the process.
    """
    path = vm.socket_path
    if vm.backend != whpx.BACKEND and not os.access(path, os.R_OK | os.W_OK):
        return None
    try:
        status = qmp_execute(path, "query-status", timeout=2)
    except (OSError, RuntimeError, ValueError):
        return None
    state = status.get("status") if isinstance(status, dict) else None
    return state if isinstance(state, str) else None


def paused_hint(vm: VMInfo, state: str) -> str:
    """What a VM QEMU has paused needs, by its run state."""
    if state == vm_power.OFF:
        return (
            f"{vm.name}: powered off, with its QEMU still there; "
            f"`ltvm vm power {vm.name} on` boots it"
        )
    if state == "io-error":
        dirs = sorted({str(vm.overlay_path.parent), str(vm.disk_dir_path)})
        return (
            f"{vm.name}: QEMU paused it on a disk write error (io-error), "
            f"usually a full filesystem under {' or '.join(dirs)}: free "
            f"space there, then `ltvm stop --force {vm.name}` and start it"
        )
    return (
        f"{vm.name}: QEMU is not running the guest (state {state}); "
        f"`ltvm stop --force {vm.name}` and start it"
    )


def _die_on_stdout(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    """die(), for a command whose --json error is a line on stdout."""
    raise CommandError(msg, code, json_line="stdout")


def cmd_exec(args: argparse.Namespace) -> int:
    if not args.exec_command:
        _die_on_stdout("vm exec requires a command to run")
    vm_claim.require(args.name, "run commands on")
    vm = VMInfo.load(args.name)

    # A cluster node on another host has no QEMU here: ssh, which goes
    # through that host, finds out whether it is up.
    if not remote_host.host_of(vm) and not is_running(vm):
        _die_on_stdout(f"VM '{args.name}' not running", EXIT_UNREACHABLE)
    # One argument is a command line the user already quoted; several
    # are an argv, which has to survive the remote shell's re-parse.
    if len(args.exec_command) == 1:
        command = args.exec_command[0]
    else:
        command = shlex.join(args.exec_command)
    use_json = bool(getattr(args, "json", False))
    try:
        # Text mode streams, so a long command shows progress as it runs.
        r = run_ssh(
            vm.ssh_host,
            command,
            timeout=args.timeout,
            stream=None if use_json else sys.stdout,
        )
    except subprocess.TimeoutExpired:
        if use_json:
            print(
                json.dumps(
                    {
                        "name": args.name,
                        "command": command,
                        "rc": EXIT_TIMEOUT,
                        "timed_out": True,
                        "stdout": "",
                        "stderr": f"timeout after {args.timeout}s",
                    },
                    indent=2,
                )
            )
            return EXIT_TIMEOUT
        die(f"timeout after {args.timeout}s", EXIT_TIMEOUT)
    hint = _connection_lost_hint(args.name, r.returncode, r.stderr)
    if use_json:
        print(
            json.dumps(
                {
                    "name": args.name,
                    "command": command,
                    "rc": r.returncode,
                    "timed_out": False,
                    "stdout": r.stdout or "",
                    "stderr": r.stderr or "",
                    **({"hint": hint} if hint else {}),
                },
                indent=2,
            )
        )
    elif hint:
        print(hint, file=sys.stderr)
    return r.returncode


def _connection_lost_hint(
    name: str, returncode: int, stderr: str | None
) -> str:
    """What to look at when ssh lost a guest mid-command, or "".

    A guest that panics (an LBUG) drops the connection with nothing but
    ssh's 255, which read as a command that ended silently.
    """
    if returncode != 255 or ssh_never_connected(returncode, stderr):
        return ""
    return (
        f"ssh lost the connection to {name} mid-command; if the guest "
        f"crashed, `ltvm vm console-log {name}` shows the panic and "
        f"`ltvm vm crash-collect {name}` collects the vmcore"
    )


def _sysrq_trigger_error(name: str, r: subprocess.CompletedProcess) -> str:
    """Why a sysrq crash trigger failed, or "" when the guest went down.

    The panic takes sshd with it, so the trigger's ssh either times out
    or ends in ssh's own 255 with the connection reset or closed; both
    mean the write landed.  A 255 from a connection that never got in,
    or any other status, means it did not.
    """
    if r.returncode == 0:
        return ""
    if r.returncode == 255 and not ssh_never_connected(r.returncode, r.stderr):
        return ""
    return (
        f"failed to trigger crash on '{name}' (rc={r.returncode}): "
        f"{(r.stderr or '').strip() or '(no stderr)'}"
    )


def cmd_nmi(args: argparse.Namespace) -> int:
    vm_claim.require(args.name, "NMI")
    vm = VMInfo.load(args.name)
    if not is_running(vm):
        _die_on_stdout(f"VM '{args.name}' not running", EXIT_UNREACHABLE)
    # QEMU's inject-nmi and the kernel.*_nmi panic sysctls are x86-only:
    # the aarch64 'virt' machine has no NMI device (QMP inject-nmi replies
    # "not currently supported"), and panic_on_unrecovered_nmi /
    # panic_on_io_nmi / unknown_nmi_panic are CONFIG_X86-gated so they
    # don't exist on arm64.  For non-x86 guests force the crash the
    # arch-independent way (sysrq), the same mechanism as
    # `crash-collect --trigger`.
    if vm.arch != "x86_64":
        _wait_crash_kernel(vm)
        try:
            r = run_ssh(vm.ssh_host, "echo c > /proc/sysrq-trigger", timeout=5)
        except subprocess.TimeoutExpired:
            pass  # panic in flight -- ssh dying is the happy path
        else:
            if err := _sysrq_trigger_error(args.name, r):
                _die_on_stdout(err)
        print(
            f"crash triggered on '{args.name}' via sysrq "
            f"({vm.arch} has no NMI; expect {_after_panic(vm)})"
        )
        return EXIT_OK
    # Ensure the injected NMI causes a panic.  QEMU microVM delivers
    # inject-nmi as an ISA SERR NMI (PCI system error, reason 0xff), handled
    # by mem_parity_error() which only panics when panic_on_unrecovered_nmi=1.
    # A guest booted by this ltvm has all three knobs set from boot (its
    # cmdline, or the sysctl.d drop-in on 4.18), so a guest that no
    # longer answers ssh -- the one an NMI is for -- still panics.  The
    # ssh here only covers a guest booted before that.
    booted_with = _booted_with_nmi_panic(vm)
    err = ""
    try:
        r = run_ssh(
            vm.ssh_host,
            "sysctl -w " + " ".join(f"{k}=1" for k in _NMI_SYSCTLS),
            timeout=10,
        )
        if r.returncode != 0:
            err = (
                f"rc={r.returncode}: "
                f"{(r.stderr or '').strip() or '(no stderr)'}"
            )
    except Exception as e:  # noqa: BLE001 - the guest may be hung
        err = str(e)
    if err and not booted_with:
        # Without these knobs the injected NMI arrives as an ISA SERR
        # the guest logs and ignores: promising a panic here would leave
        # the user waiting for a vmcore that was never coming.
        _die_on_stdout(
            f"failed to set NMI panic sysctls on '{args.name}' ({err}), "
            f"and it was booted before ltvm set them at boot, so an NMI "
            f"would be ignored.  `ltvm stop {args.name} && ltvm start "
            f"{args.name}` boots it with them.",
        )
    if err:
        print(
            f"note: no ssh to '{args.name}' ({err}); its NMI panic "
            f"settings were set at boot",
            file=sys.stderr,
        )
    else:
        # The guest answers, so it can say whether kdump is ready; a
        # hung one, which an NMI is mostly for, is not waited on.
        _wait_crash_kernel(vm)
    try:
        _qmp_nmi(vm.socket_path)
    except Exception as e:
        _die_on_stdout(f"failed to inject NMI into '{args.name}': {e}")
    print(f"NMI injected into '{args.name}' (expect {_after_panic(vm)})")
    return EXIT_OK


def _after_panic(vm: VMInfo) -> str:
    if host_dump.booted_with(vm):
        return "panic, a dump on the host, then a reboot"
    return "panic + kdump reboot"


def _booted_with_nmi_panic(vm: VMInfo) -> bool:
    """Whether the guest's running QEMU boots it with NMI_PANIC_ARGS.

    A VM booted before ltvm put them on the cmdline relies on the ssh in
    cmd_nmi.  4.18 ignores sysctl.* on the cmdline, but its drop-in was
    written by the same ltvm, at the create or start that booted it.
    """
    from .qemu_run import NMI_PANIC_ARGS

    try:
        argv = Path(f"/proc/{vm.pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    want = NMI_PANIC_ARGS.split()[1].encode()
    return any(want in a for a in argv)


def _vm_kernel_build_id(vm: VMInfo) -> str | None:
    """GNU build ID of the kernel running in `vm`.

    /sys/kernel/notes carries the same ELF notes the vmlinux does, so
    the ID parsed here can be compared directly against elf_build_id()
    of a candidate vmlinux.  The notes are fetched as hex and parsed
    here rather than by a script on the VM, which keeps the quoting
    simple and works on any image with od(1).
    """
    try:
        r = run_ssh(
            vm.ssh_host,
            "od -An -v -tx1 /sys/kernel/notes 2>/dev/null | tr -d ' \\n'",
            timeout=15,
        )
    except Exception:
        return None
    if r.returncode != 0 or not (r.stdout or "").strip():
        return None
    try:
        data = bytes.fromhex((r.stdout or "").strip())
    except ValueError:
        return None

    i = 0
    while i + 12 <= len(data):
        namesz = int.from_bytes(data[i : i + 4], "little")
        descsz = int.from_bytes(data[i + 4 : i + 8], "little")
        ntype = int.from_bytes(data[i + 8 : i + 12], "little")
        name = data[i + 12 : i + 12 + namesz].rstrip(b"\0")
        off = i + 12 + ((namesz + 3) // 4) * 4
        # NT_GNU_BUILD_ID == 3
        if ntype == 3 and name == b"GNU" and descsz:
            return data[off : off + descsz].hex()
        i = off + ((descsz + 3) // 4) * 4
    return None


# ── crash-collect ────────────────────────────────────────


# How long `crash-collect --trigger` waits for a dump to be written, by the
# host or by the guest's kdump.
HOST_DUMP_WAIT = 600


def cmd_crash_collect(args: argparse.Namespace) -> int:
    from .cli.util import _claim_error, _stdout_to_stderr, died_as_error

    use_json = bool(getattr(args, "json", False))
    err = _claim_error([args.name], "collect a crash from", use_json)
    if err is not None:
        return err
    result: dict[str, Any] = {}
    try:
        with _stdout_to_stderr(use_json), died_as_error():
            rc = _crash_collect(args, result)
    except CommandError as e:
        e.json_line = "stderr"
        raise
    if use_json and result:
        print(json.dumps({"vm": args.name, **result, "rc": rc}))
    return rc


def _crash_collect(args: argparse.Namespace, result: dict[str, Any]) -> int:
    """Collect the dump; *result* gets what --json prints once there is
    one."""
    vm = VMInfo.load(args.name)
    raw_outdir = getattr(args, "outdir", None)
    outdir = Path(raw_outdir) if raw_outdir else Path.home() / "ltvm-crashes"
    outdir.mkdir(parents=True, exist_ok=True)
    if remote_host.host_of(vm):
        return _collect_from_host(args, vm, outdir, result)
    running = is_running(vm)
    host = running and host_dump.booted_with(vm)

    if args.trigger:
        if not running:
            die(f"VM '{args.name}' not running, can't trigger crash")
        _wait_crash_kernel(vm)
        print(f"triggering crash on {args.name}...")
        # File times come from the kernel's coarse clock, which lags this.
        fired = time.time() - 1
        # The trigger's expected success case is ssh dying mid-command
        # as the kernel panics: a timeout, or ssh's 255 with the
        # connection reset (_sysrq_trigger_error).  Any other failure
        # means the sysrq write did not happen (auth, permissions,
        # command not found), and we'd hang forever waiting for a
        # kdump that never happens -- fail loud.  A clean rc == 0 is
        # unusual (kernel usually dies before ssh returns) but still
        # valid; fall through to the wait-for-reboot loop.
        try:
            r = run_ssh(vm.ssh_host, "echo c > /proc/sysrq-trigger", timeout=5)
        except subprocess.TimeoutExpired:
            pass  # panic in flight; proceed to wait-for-reboot
        else:
            if err := _sysrq_trigger_error(args.name, r):
                die(err)

        if host:
            print("waiting for the host to dump it...", end="", flush=True)
            deadline = time.monotonic() + HOST_DUMP_WAIT
            while host_dump.latest(args.name, since=fired) is None:
                if time.monotonic() > deadline:
                    die(
                        f"\nno dump of '{args.name}' after "
                        f"{HOST_DUMP_WAIT}s; see `ltvm vm console-log "
                        f"{args.name}`",
                        EXIT_TIMEOUT,
                    )
                print(".", end="", flush=True)
                time.sleep(1)
            print(" done")
            print("waiting for reboot...", end="", flush=True)
        else:
            print("waiting for kdump + reboot...", end="", flush=True)
        wait = args.wait
        if wait is None:
            wait = 120 if host else HOST_DUMP_WAIT
        began = time.monotonic()
        time.sleep(5)
        while time.monotonic() - began < wait + 5:
            try:
                # The loop retries; run_ssh's backoff would stall it.
                r = run_ssh(vm.ssh_host, "true", timeout=3, retry_connect=False)
                if r.returncode == 0:
                    print(f" up after {time.monotonic() - began:.0f}s")
                    break
            except subprocess.TimeoutExpired:
                pass
            print(".", end="", flush=True)
            time.sleep(1)
        else:
            die(
                f"\nVM '{args.name}' did not come back after {wait + 5}s; "
                "once it does, collect the dump with `ltvm vm crash-collect "
                f"{args.name}`, without --trigger",
                EXIT_TIMEOUT,
            )

    # GNU build ID of the kernel the VM is actually running.  The
    # kernel artifact dir is keyed on kernel VERSION, so a rebuild
    # overwrites vmlinux in place: the newest vmlinux on disk can have
    # the same "uname -r" as this VM while being a different binary.
    # drgn matches on build ID alone, so capture it here and compare
    # below rather than handing triage a vmlinux that cannot work.
    # The QEMU that dumped a guest still runs the kernel it crashed.
    running_build_id = _vm_kernel_build_id(vm) if running else None

    # The watcher can finish writing the dump while SSH reconnects.
    host_dir = host_dump.latest(args.name)
    if not running and host_dir is None:
        die(f"VM '{args.name}' not running")

    ts = time.strftime("%Y%m%d-%H%M%S")
    local_dir = outdir / f"crash-{args.name}-{ts}"
    local_vmcore = local_dir / "vmcore"
    if host_dir is not None and (host or not running):
        size = (host_dir / host_dump.VMCORE).stat().st_size
        print(f"found: {host_dir / host_dump.VMCORE} ({size >> 20} MiB)")
        try:
            host_dump.copy_dump(host_dir, local_dir)
        except OSError as e:
            die(f"failed to copy {host_dir}: {e}")
        print(f"vmcore: {local_vmcore}")
    else:
        _fetch_guest_vmcore(args, vm, local_dir)

    result.update(
        dir=str(local_dir), vmcore=str(local_vmcore), vmlinux=None, match=None
    )
    return _triage_vmcore(args, vm, local_dir, running_build_id, result)


def _collect_from_host(
    args: argparse.Namespace,
    vm: VMInfo,
    outdir: Path,
    result: dict[str, Any],
) -> int:
    """Collect the dump of a cluster node on another host: that host's
    ltvm triggers, waits and collects, and the result comes here."""
    from .cli.util import split_json_error

    host = vm.remote_host
    cmd = ["vm", "crash-collect", vm.name, "--json"]
    if args.trigger:
        cmd.append("--trigger")
    if args.wait is not None:
        cmd += ["--wait", str(args.wait)]
    print(f"collecting on {host}...", flush=True)
    limit = 2 * HOST_DUMP_WAIT + (args.wait or 0) + 600
    try:
        r = remote_host.run_host_ltvm(host, cmd, timeout=limit)
    except subprocess.TimeoutExpired:
        die(f"{host}: no answer in {limit}s", EXIT_TIMEOUT)
    progress, why = split_json_error(r.stderr)
    if progress.strip():
        print(progress.rstrip(), file=sys.stderr)
    try:
        there = json.loads(r.stdout.splitlines()[-1])["dir"]
    except (IndexError, KeyError, TypeError, ValueError):
        why = why or f"collected no dump of '{vm.name}' (rc={r.returncode})"
        die(f"{host}: {why}", r.returncode or 1)
    local_dir = outdir / Path(there).name
    copied = remote_host.fetch_dir(host, there, local_dir)
    if copied:
        die(f"the dump is in {there} on {host}; not copied here: {copied}")
    print(f"vmcore: {local_dir / 'vmcore'}")
    result.update(
        dir=str(local_dir),
        vmcore=str(local_dir / "vmcore"),
        vmlinux=None,
        match=None,
    )
    return _triage_vmcore(args, vm, local_dir, _vm_kernel_build_id(vm), result)


def _fetch_guest_vmcore(
    args: argparse.Namespace, vm: VMInfo, local_dir: Path
) -> None:
    """Copy the newest vmcore kdump left in the guest's /var/crash into
    *local_dir*."""
    print("finding vmcore...")
    # Support both RHEL format (/var/crash/*/vmcore) and
    # Ubuntu kdump-tools format (/var/crash/<ts>/dump.<ts>)
    try:
        r = run_ssh(
            vm.ssh_host,
            "find /var/crash -maxdepth 3 -type f"
            r" \( -name 'vmcore' -o -name 'dump.*' \)"
            " -exec ls -dt {} + 2>/dev/null | head -1",
            timeout=10,
        )
    except subprocess.TimeoutExpired as e:
        die(
            f"timed out after {e.timeout}s probing /var/crash on '{args.name}'",
            EXIT_TIMEOUT,
        )
    if r.returncode != 0:
        # SSH failure (host unreachable, key mismatch, etc.) -- surface
        # the real error rather than the misleading "no vmcore found".
        die(
            f"failed to probe /var/crash on '{args.name}' "
            f"(rc={r.returncode}): {(r.stderr or r.stdout or '').strip()}",
        )
    vmcore_path = r.stdout.strip()
    if not vmcore_path:
        die("no vmcore found in /var/crash/")

    r = run_ssh(vm.ssh_host, f"ls -lh {shlex.quote(vmcore_path)}", timeout=5)
    print(f"found: {r.stdout.strip()}")

    local_dir.mkdir(parents=True, exist_ok=True)
    local_vmcore = local_dir / "vmcore"

    print(f"copying vmcore to {local_vmcore}...")
    try:
        r = run(
            sshpass_scp_argv(
                f"root@{vm.ssh_host}:{vmcore_path}",
                str(local_vmcore),
            ),
            capture_output=False,
            timeout=300,
        )
    except subprocess.TimeoutExpired as e:
        local_vmcore.unlink(missing_ok=True)
        die(
            f"timed out after {e.timeout}s copying vmcore from '{args.name}'",
            EXIT_TIMEOUT,
        )
    if r.returncode != 0:
        local_vmcore.unlink(missing_ok=True)
        die("failed to copy vmcore")

    # Make vmcore readable by non-root so triage tools (run as SUDO_USER)
    # can open it.
    local_vmcore.chmod(0o644)

    print(f"vmcore: {local_vmcore}")


def _triage_vmcore(
    args: argparse.Namespace,
    vm: VMInfo,
    local_dir: Path,
    running_build_id: str | None,
    result: dict[str, Any],
) -> int:
    """Pair the collected vmcore with its vmlinux, and triage it with
    --mod-dir."""
    local_vmcore = local_dir / "vmcore"

    if not vm.os_id:
        raise RuntimeError(f"VM '{vm.name}' has no os_id; recreate it")

    def symbols_for(kernel: Path) -> Path | None:
        current = kernel.with_name("vmlinux")
        if current.exists():
            return current
        if running_build_id:
            archived = kernel.with_name(f"vmlinux-{running_build_id}")
            if elf_build_id(archived) == running_build_id:
                return archived
        return None

    vmlinux = symbols_for(Path(vm.kernel)) if vm.kernel else None
    if vmlinux is None:
        try:
            arts = resolve_os_artifacts(vm.os_id, arch=vm.arch)
            vmlinux = symbols_for(arts.kernel)
        except FileNotFoundError as e:
            print(
                f"warning: kernel artifacts not found for os_id={vm.os_id}: {e}",
                file=sys.stderr,
            )

    if vmlinux is None:
        # Without vmlinux the dump is unusable for symbol-aware triage,
        # so this should not be a silent success.  Print where the dump
        # lives so the user can run triage manually after fetching the
        # right vmlinux, then exit non-zero.
        print(
            "warning: no vmlinux found; triage skipped",
            file=sys.stderr,
        )
        print(f"vmcore dir: {local_dir}")
        return EXIT_NOT_FOUND

    vmlinux_build_id = elf_build_id(vmlinux)
    if running_build_id and running_build_id != vmlinux_build_id:
        # A rebuild of the same kernel version replaces vmlinux in
        # place but archives the outgoing one as vmlinux-<build id>
        # (kernel_build.archive_outgoing_vmlinux); prefer that when it
        # is the build this vmcore came from.
        archived = vmlinux.parent / f"vmlinux-{running_build_id}"
        if elf_build_id(archived) == running_build_id:
            why = (
                "is from a later build"
                if vmlinux_build_id
                else "has no readable build ID"
            )
            print(
                f"note: {vmlinux.name} {why}; using "
                f"{archived.name}, which matches this vmcore"
            )
            vmlinux = archived
            vmlinux_build_id = running_build_id

    if not running_build_id or not vmlinux_build_id:
        match = "unknown"
        problem = "could not be verified against this vmcore"
    elif running_build_id != vmlinux_build_id:
        match = "NO"
        problem = "does not match this vmcore"
    else:
        match = "yes"
        problem = ""
    result.update(vmlinux=str(vmlinux), match=match)
    if problem:
        print(
            f"warning: using {vmlinux}, which {problem}\n"
            f"  vmcore kernel build ID:  {running_build_id or 'unknown'}\n"
            f"  vmlinux  build ID:       {vmlinux_build_id or 'unknown'}\n"
            "  Symbols from another build give wrong triage results.\n"
            "  Fetch matching kernel symbols for symbol-aware triage.",
            file=sys.stderr,
        )
        if (local_dir / "vmcore-dmesg.txt").exists():
            print(
                "  The crash directory also contains vmcore-dmesg.txt.",
                file=sys.stderr,
            )
    # Record what this dump was paired with, so the mismatch is still
    # diagnosable later when artifacts have moved on again.
    try:
        (local_dir / "kernel-build-id.txt").write_text(
            f"vmcore_kernel_build_id={running_build_id or 'unknown'}\n"
            f"vmlinux={vmlinux}\n"
            f"vmlinux_build_id={vmlinux_build_id or 'unknown'}\n"
            f"match={match}\n"
        )
    except OSError:
        pass

    if args.mod_dir:
        print("running lustre triage...")
        sudo_user = os.environ.get("SUDO_USER")
        # Search candidates in order: env var, $HOME, SUDO_USER's home.
        candidates: list[Path] = []
        env_script = os.environ.get("LTVM_TRIAGE_SCRIPT")
        if env_script:
            candidates.append(Path(env_script))
        homes = [Path.home()]
        if sudo_user:
            import pwd

            try:
                homes.append(Path(pwd.getpwnam(sudo_user).pw_dir))
            except KeyError:
                pass
        for home in homes:
            candidates.append(
                home
                / "llm_code_and_review_tools/lustre-drgn-tools/lustre_triage.py"
            )
        triage_script = next((c for c in candidates if c.exists()), None)
        if not triage_script:
            print(
                "triage script not found (set LTVM_TRIAGE_SCRIPT to lustre_triage.py path)"
            )
            print(f"vmcore dir: {local_dir}")
            return EXIT_OK
        # Run triage as SUDO_USER so user-installed packages (drgn) are
        # on the Python path.  Fall back to plain python3 if not sudo.
        python_cmd = ["python3"]
        if sudo_user:
            python_cmd = ["sudo", "-u", sudo_user, "python3"]
        triage_r = run(
            python_cmd
            + [
                str(triage_script),
                "--vmcore",
                str(local_vmcore),
                "--vmlinux",
                str(vmlinux),
                "--mod-dir",
                args.mod_dir,
                "--pretty",
            ],
            capture_output=False,
            timeout=120,
        )
        if triage_r.returncode != 0:
            print(
                f"warning: triage script failed (rc={triage_r.returncode})",
                file=sys.stderr,
            )
        print(f"\nvmcore dir: {local_dir}")
    else:
        print(f"vmcore dir: {local_dir}")
        print("run triage:")
        print(
            f"  crash-tool recipes lustre "
            f"--vmcore {local_vmcore} "
            f"--vmlinux {vmlinux} "
            f"--mod-dir <build-tree>"
        )
    return EXIT_OK


# ── snapshots ────────────────────────────────────────────


def cmd_snapshot(args: argparse.Namespace) -> None:
    """Snapshot a VM's root disk, or delete such a snapshot."""
    if delete := getattr(args, "delete", None):
        _refuse_memory_tag(delete, "delete")
        done = f"snapshot '{delete}' deleted from {args.name}"
        _change_root_disk(
            args.name, "snapshot", "-d", delete, "to delete snapshot", done
        )
        return
    if args.tag:
        _refuse_memory_tag(args.tag, "create")
    tag = args.tag or f"snap-{time.strftime('%Y%m%d-%H%M%S')}"
    done = f"snapshot '{tag}' created for {args.name}"
    _change_root_disk(args.name, "snapshot", "-c", tag, "for snapshot", done)


def _change_root_disk(
    name: str, verb: str, flag: str, tag: str, reason: str, done: str
) -> None:
    """`qemu-img snapshot FLAG TAG` on a VM's root disk.  A VM that runs is
    stopped for it, as only QEMU may write an overlay it has open."""
    from .mem_snapshot import overlay_tags

    vm = VMInfo.load(name)
    _require_manageable(vm, verb)
    with _in_hand([name], verb):
        vm = _recheck(vm, verb)
        _require_signalable(vm, f"vm {verb}")
        overlay = str(vm.overlay_path)
        if is_running(vm) and vm_power.is_off(vm):
            # Starting it again would power it on.
            die(f"cannot {verb}: {paused_hint(vm, vm_power.OFF)}")
        # Nothing is stopped for a tag that is not there.
        if flag != "-c" and tag not in overlay_tags(vm):
            die(f"{verb} failed: snapshot '{tag}' not found")
        with _while_stopped(vm, reason, done):
            r = run([QEMU_IMG, "snapshot", flag, tag, overlay])
            if r.returncode != 0:
                why = (r.stderr or "").strip() or "qemu-img failed"
                raise RuntimeError(f"{verb} failed: {why}")
    print(done)


def _refuse_memory_tag(tag: str, verb: str) -> None:
    """The root disk's half of a memory snapshot is not a disk snapshot:
    restored alone it would not match the data disks."""
    from .mem_snapshot_qmp import root_snapshot_name

    prefix = root_snapshot_name("")
    if tag.startswith(prefix):
        die(
            f"'{tag}' belongs to the memory snapshot "
            f"'{tag[len(prefix) :]}'; {verb} it with --memory, or with "
            f"ltvm cluster snapshot/restore for a cluster"
        )
    if tag.isdigit():
        # qemu-img takes a number as a snapshot ID before a tag, which
        # can select a memory snapshot's root disk.
        die(f"'{tag}' is a number, which qemu-img reads as a snapshot ID")


def cmd_restore(args: argparse.Namespace) -> None:
    vm = VMInfo.load(args.name)

    if not args.tag:
        print(f"snapshots for {vm.name}:", flush=True)
        r = run(
            [QEMU_IMG, "snapshot", "-l", "-U", str(vm.overlay_path)],
            capture_output=False,
        )
        if r.returncode != 0:
            die(f"cannot list the snapshots of {vm.name}")
        from . import mem_snapshot

        snaps = mem_snapshot.list_snapshots(mem_snapshot.VM, vm.name)
        if snaps:
            print(mem_snapshot.format_list(vm.name, snaps))
            print(f"(restore one with: ltvm vm restore {vm.name} TAG --memory)")
        return
    _refuse_memory_tag(args.tag, "restore")

    done = f"restored {vm.name} to '{args.tag}'"
    _change_root_disk(
        vm.name, "restore", "-a", args.tag, "before restore", done
    )


# ── reimage ──────────────────────────────────────────────


def refuse_spanning_node(name: str) -> None:
    """A node of a cluster that spans hosts has its address on their
    network, its LNet config and the other nodes' keys on its root disk,
    and only `cluster create` puts them there."""
    for cname in ClusterInfo.all_names():
        try:
            nodes = ClusterInfo.load(cname).get_nodes()
        except (ClusterNotFound, RuntimeError, ValueError):
            continue
        if len({n.host for n in nodes}) < 2:
            continue
        if any(n.name == name for n in nodes):
            die(
                f"{name}: cluster {cname} spans hosts, and a new root disk "
                f"would lose the node's link to the others; destroy and "
                f"create the cluster instead"
            )


@contextmanager
def _new_disk_recorded(vm: VMInfo, fresh: Path) -> Iterator[None]:
    """Keep *vm* down if the block fails once *fresh* is its root disk: its
    record may be of the old one."""
    try:
        yield
    except BaseException as e:
        if fresh.exists():
            raise
        raise _Unfit(
            f"{vm.name} has a new root disk, but its record was not "
            f"written: {str(e) or 'interrupted'}.  It is stopped; run the same "
            f"`ltvm vm reimage` again before you start it",
            130 if isinstance(e, KeyboardInterrupt) else EXIT_ERROR,
        ) from e


def cmd_reimage(args: argparse.Namespace) -> None:
    """Give a VM a new root disk, from another target's image or booting
    another kernel, and start it.

    It keeps its name, addresses, size and data disks, so a Lustre
    server moves to another OS release with its targets as they are.
    Everything on the old root disk goes, its snapshots included.
    """
    from . import artifact_lock, mem_snapshot
    from .target_config import ARTIFACTS_DIR

    name = args.name
    wait = getattr(args, "wait", 0)
    with _in_hand([name], "reimage"), ExitStack() as held:
        vm = VMInfo.load(name)
        refuse_spanning_node(name)
        _require_manageable(vm, "reimage")
        _require_signalable(vm, "vm reimage")
        if vm.backend or vm.fork_ram:
            die(f"{name}: only an ordinary QEMU VM can be reimaged")
        artifacts = ARTIFACTS_DIR / args.target / vm.arch
        if artifacts.is_dir():
            held.enter_context(artifact_lock.using(artifacts))
        # The create options it checks an image against, as the VM has them.
        args.arch, args.mem, args.variant = vm.arch, vm.mem, vm.variant
        args.shmrdma, args.host_node = vm.shmrdma, vm.host_node
        args.p2pmem = vm.p2pmem
        _, image, kernel, kver, target, variant = _resolve_os_and_kernel(
            args, vm.nics
        )
        _check_root_size_fits(vm.root_size, image)

        overlay = vm.overlay_path
        fresh = overlay.with_name(f".{overlay.name}.new")
        as_user = _user_can_write(overlay.parent)
        make = _checked if as_user else _sudo_checked
        done = f"{name}: {vm.os_id} {vm.kver} -> {target} {kver}"
        why = "to change its root disk"
        try:
            _create_overlay(vm, image, fresh, make)
            with (
                _while_stopped(vm, why, done, boot=True, wait=wait),
                _new_disk_recorded(vm, fresh),
            ):
                make(["mv", "-f", str(fresh), str(overlay)])
                mem_snapshot.remove_scope(mem_snapshot.VM, name)
                vm.image, vm.base_image = image, Path(image).name
                vm.image_id = _image_id(image)
                vm.kernel, vm.kver = kernel, kver
                vm.kernel_id = _image_id(kernel)
                vm.os_id, vm.variant = target, variant
                vm.shmrdma_kmod = shmrdma.image_has_kmod(image)
                vm.last_deploy, vm.build_path, vm.setup_source = 0, "", ""
                if not as_user:
                    _chown_disks_to_sudo_user(vm)
                vm.save()
                print(done)
        except BaseException:
            if fresh.exists():
                make(["rm", "-f", str(fresh)])
            raise


# ── set ──────────────────────────────────────────────────


def cmd_set(args: argparse.Namespace) -> None:
    """Change the vCPUs, memory, NUMA layout, disk cache or eth0 speed of
    a stopped VM.

    All are read from the .info file each time QEMU is launched, so
    the new values take effect at the next start, and the VM keeps its
    disks and everything installed on them -- unlike destroying and
    recreating it.  The VM must be stopped: a running QEMU would keep
    its old size, and `list` would then report values it isn't using.
    """
    if getattr(args, "live", False):
        whpx_create.set_live(args)
        return
    numa = getattr(args, "numa_nodes", None)
    dist_inline = getattr(args, "numa_dist", None)
    dist_file = getattr(args, "numa_dist_file", None)
    cache = getattr(args, "disk_cache", None)
    shm = getattr(args, "shmrdma", None)
    host_node = getattr(args, "host_node", None)
    if host_node is not None:
        host_node = max(host_node, -1)
    p2p = getattr(args, "p2pmem", None)
    ksm = getattr(args, "ksm", None)
    pin = getattr(args, "pin", None)
    l3 = getattr(args, "l3_bind", None)
    reporting = getattr(args, "page_reporting", None)
    reclaim = getattr(args, "guest_reclaim", None)
    zeroing = getattr(args, "init_on_free", None)
    nesting = getattr(args, "nesting", None)
    kdump = getattr(args, "kdump", None)
    speed_arg = getattr(args, "eth0_speed", None)
    set_kernel = bool(getattr(args, "current_kernel", None))
    if (
        not set_kernel
        and args.vcpus is None
        and args.mem is None
        and numa is None
        and dist_inline is None
        and dist_file is None
        and cache is None
        and shm is None
        and host_node is None
        and p2p is None
        and ksm is None
        and pin is None
        and l3 is None
        and reporting is None
        and reclaim is None
        and zeroing is None
        and nesting is None
        and kdump is None
        and speed_arg is None
    ):
        die(
            "nothing to set: give --vcpus, --mem, --numa-nodes, "
            "--numa-dist[-file], --disk-cache, --host-node, --shmrdma, "
            "--p2pmem, --ksm, --pin, --l3-bind, --page-reporting, "
            "--guest-reclaim, --init-on-free, --nesting, --kdump, "
            "--eth0-speed and/or --current-kernel"
        )
    if shm == "none":
        shm = ""
    if shm:
        _check_shmrdma_socket(shm)
    speed: int | None = None
    if speed_arg is not None and speed_arg != "default":
        try:
            speed = parse_speed(speed_arg)
        except NicSpecError as e:
            die(f"--eth0-speed: {e}")
    if cache == "default":
        cache = ""
    if cache and cache not in DISK_CACHE_MODES:
        die(
            f"--disk-cache {cache}: not one of "
            f"{', '.join(DISK_CACHE_MODES)} or default"
        )
    if args.vcpus is not None and args.vcpus <= 0:
        die(f"--vcpus must be > 0 (got {args.vcpus})")
    if args.mem is not None and args.mem <= 0:
        die(f"--mem must be > 0 (got {args.mem})")

    vm_claim.require(args.name, "change")
    with _in_hand([args.name], "set"):
        vm = VMInfo.load(args.name)
        if is_running(vm):
            die(f"{vm.name} is running; stop it first (`ltvm stop {vm.name}`)")
        if vm.backend:
            whpx_create.check_set(vm, args)

        changes = []
        if args.vcpus is not None and args.vcpus != vm.vcpus:
            changes.append(f"vcpus {vm.vcpus} -> {args.vcpus}")
            vm.vcpus = args.vcpus
        if args.mem is not None and args.mem != vm.mem:
            changes.append(f"mem {vm.mem}M -> {args.mem}M")
            vm.mem = args.mem
        if numa is not None and numa != vm.numa_nodes:
            changes.append(f"numa nodes {vm.numa_nodes} -> {numa}")
            vm.numa_nodes = numa
        if shm is not None and shm != vm.shmrdma:
            if shm:
                _check_shmrdma_image(vm, shm)
            changes.append(f"shmrdma {vm.shmrdma or 'none'} -> {shm or 'none'}")
            vm.shmrdma = shm
        if host_node is not None and host_node != vm.host_node:
            problem = host_node_problem(host_node, backend=vm.backend)
            if problem:
                die(problem)
            changes.append(f"host node {vm.host_node} -> {host_node}")
            vm.host_node = host_node
        if p2p is not None:
            p2p = "" if p2p == "none" else p2p
            if p2p:
                why = p2pmem.problem(p2p, vm.shmrdma, vm.nics)
                if why:
                    die(why)
                if shmrdma.image_has_p2pmem(vm.image) is False:
                    die(_P2PMEM_NO_KMOD.format(image=vm.image))
                p2p = str(p2pmem.parse(p2p))
            if p2p != vm.p2pmem:
                changes.append(
                    f"p2pmem {vm.p2pmem or 'none'} -> {p2p or 'none'}"
                )
                vm.p2pmem = p2p
        if pin is not None:
            want = {"on": True, "off": False, "default": None}[pin]
            if want != vm.pin:
                changes.append(
                    f"pin {_pin_label(vm.pin)} -> {_pin_label(want)}"
                )
                vm.pin = want
        if l3 is not None:
            want = {"on": True, "off": False, "default": None}[l3]
            if want != vm.l3_bind:
                changes.append(
                    f"l3 bind {_pin_label(vm.l3_bind)} -> {_pin_label(want)}"
                )
                vm.l3_bind = want
        if reporting is not None:
            want = {"on": True, "off": False, "default": None}[reporting]
            if want != vm.page_reporting:
                changes.append(
                    f"page reporting {page_reporting.label(vm.page_reporting)}"
                    f" -> {page_reporting.label(want)}"
                )
                vm.page_reporting = want
        if reclaim is not None:
            want = {"on": True, "off": False, "default": None}[reclaim]
            if want != vm.guest_reclaim:
                changes.append(
                    f"guest reclaim {guest_reclaim.label(vm.guest_reclaim)}"
                    f" -> {guest_reclaim.label(want)}"
                )
                vm.guest_reclaim = want
        if zeroing is not None:
            want = {"on": True, "off": False, "default": None}[zeroing]
            if want != vm.init_on_free:
                changes.append(
                    f"init_on_free {guest_reclaim.label(vm.init_on_free)}"
                    f" -> {guest_reclaim.label(want)}"
                )
                vm.init_on_free = want
        if nesting is not None and (nesting == "on") != vm.nesting:
            changes.append(
                f"nesting {'on' if vm.nesting else 'off'} -> {nesting}"
            )
            vm.nesting = nesting == "on"
        if kdump is not None:
            want = {"on": True, "off": False, "default": None}[kdump]
            if want != vm.kdump:
                changes.append(
                    f"kdump {host_dump.label(vm.kdump)} -> {host_dump.label(want)}"
                )
                vm.kdump = want
        if ksm is not None and (ksm == "off") != vm.no_ksm:
            changes.append(f"ksm {'off' if vm.no_ksm else 'on'} -> {ksm}")
            vm.no_ksm = ksm == "off"
            if vm.no_ksm and is_macos():
                print(_NO_KSM_MACOS, file=sys.stderr)
        if dist_inline == "default":
            dist = ""
        else:
            try:
                dist = numa_dist.resolve(dist_inline, dist_file, vm.numa_nodes)
            except numa_dist.NumaDistError as e:
                die(str(e))
        if (dist_inline is not None or dist_file is not None) and (
            dist != vm.numa_dist
        ):
            changes.append(
                f"numa dist {vm.numa_dist or 'default'} -> {dist or 'default'}"
            )
            vm.numa_dist = dist
        elif vm.numa_dist:
            # A new node count must still fit the stored table.
            why = numa_dist.problem(
                numa_dist.parse_matrix(vm.numa_dist), vm.numa_nodes
            )
            if why:
                die(
                    f"{why}; {vm.name} keeps its --numa-dist table: give a new "
                    f"one, or --numa-dist default"
                )
        if cache is not None and cache != vm.disk_cache:
            if cache not in ("", "none") and (vm.share_disks or vm.disks_from):
                die(
                    f"--disk-cache {cache}: {vm.name}'s disks are shared, and "
                    f"shared disks are always cache=none"
                )
            changes.append(
                f"disk cache {vm.disk_cache or 'default'} -> "
                f"{cache or 'default (' + default_disk_cache() + ')'}"
            )
            vm.disk_cache = cache
        if speed_arg is not None and speed != vm.eth0_speed:
            changes.append(
                f"eth0 speed {_speed_label(vm.eth0_speed)} -> {_speed_label(speed)}"
            )
            vm.eth0_speed = speed
        if set_kernel:
            if not vm.kernel:
                die(f"{vm.name} records no kernel; recreate it")
            cur = kernel_store.current_kernel(Path(vm.kernel).parent)
            if cur is None:
                die(f"no kernel in {Path(vm.kernel).parent}")
            ident = _image_id(str(cur))
            if str(cur) != vm.kernel or ident != vm.kernel_id:
                # The guest's modules are still the old kernel's: the user
                # copies the new ones in after the next start.
                changes.append(f"kernel {vm.kernel} -> {cur}")
                vm.kernel = str(cur)
                vm.kernel_id = ident
        problem = numa_problem(
            vm.vcpus,
            vm.mem,
            vm.numa_nodes,
            vm.shared_ram and not vm.backend,
            vm.arch,
        ) or (nic_numa_problem(vm.nics, vm.numa_nodes))
        if vm.backend and (shm is not None or numa is not None):
            problem = problem or whpx.shm_problem(
                vm.shmrdma, vm.nics, vm.numa_nodes
            )
        if problem:
            die(problem)
        if not changes:
            print(f"{vm.name}: no change")
            return

        vm.save()
        print(f"{vm.name}: {', '.join(changes)} (takes effect at next start)")


def _speed_label(speed: int | None) -> str:
    """A stored eth0 speed as `vm set` reports it."""
    if speed is None:
        return f"default ({DEFAULT_SPEED})"
    return str(speed) if speed else "none"


# ── doctor ───────────────────────────────────────────────


def _check_export_tools() -> list[str]:
    """Return warning lines for missing `ltvm target export` deps.

    Split out so tests can exercise the check directly without
    mocking the rest of cmd_doctor.  `ltvm install` is the fixer for
    anything listed here.

    Nothing on macOS: export drives losetup and mount, so it cannot run
    there whatever is installed, and `ltvm install` does not try to
    provide these.  Counting them made doctor exit non-zero forever on
    every Mac; cmd_doctor prints a note instead, the way it skips the
    other Linux-only checks.  Nothing either on a host that is not x86,
    which has no package for GRUB's i386-pc modules.
    """
    import shutil as _shutil

    from ltvm_pkg import image_export

    if is_macos() or not image_export.x86_grub_packaged():
        return []

    warnings: list[str] = []
    for tool in ("parted", "qemu-img", "mkfs.vfat"):
        if _shutil.which(QEMU_IMG if tool == "qemu-img" else tool) is None:
            warnings.append(
                f"missing host tool: {tool} (needed by `ltvm target export`)"
            )
    for pair in (
        ("grub2-install", "grub-install"),
        ("grub2-mkimage", "grub-mkimage"),
    ):
        if all(_shutil.which(t) is None for t in pair):
            warnings.append(
                f"missing host tool: {'/'.join(pair)} "
                "(needed by `ltvm target export`)"
            )
    for kind, d, _, _ in image_export.grub_module_dirs():
        if not d.is_dir():
            warnings.append(
                f"missing GRUB {kind} modules: {d} "
                "(needed by `ltvm target export`)"
            )
    return warnings


def _check_artifacts_disk_usage() -> tuple[list[str], str | None]:
    """Disk-usage probe for the volume containing ``artifacts/``.

    Returns (warnings, info_line).  ``warnings`` go into the doctor's
    issue count; ``info_line`` is always printed regardless so the user
    sees current capacity even when nothing is wrong.

    We stat the volume itself rather than walking artifacts/ -- a 200GB+
    artifact tree can hold millions of files (kernel module trees,
    ccache shards) and a recursive walk would stall doctor for tens of
    seconds.  ``ltvm clean`` already itemizes per-artifact bytes.
    """
    import shutil as _sh

    from .target_config import ARTIFACTS_DIR

    probe_path = (
        ARTIFACTS_DIR if ARTIFACTS_DIR.exists() else ARTIFACTS_DIR.parent
    )
    if not probe_path.exists():
        return [], None
    try:
        usage = _sh.disk_usage(probe_path)
    except OSError:
        return [], None

    free_pct = usage.free / max(usage.total, 1) * 100
    info = (
        f"disk: {format_bytes(usage.free)} free of "
        f"{format_bytes(usage.total)} ({free_pct:.0f}% free) on "
        f"the volume holding artifacts/"
    )

    warnings: list[str] = []
    LOW_FREE_BYTES = 20 * 1024**3  # 20 GiB
    LOW_FREE_PCT = 10.0
    if usage.free < LOW_FREE_BYTES or free_pct < LOW_FREE_PCT:
        warnings.append(
            f"low free disk: {format_bytes(usage.free)} "
            f"({free_pct:.0f}% free) -- run `ltvm clean` to "
            "preview prunable artifacts"
        )
    return warnings, info


def _st_dev(path: Path) -> int | None:
    try:
        return path.stat().st_dev
    except OSError:
        return None


def _check_vm_disk_usage() -> tuple[list[str], list[str]]:
    """Free space where VM disks live, and VMs QEMU has paused.

    A VM's disks are sparse and grow as the guest writes, so the
    filesystem under them filling up does not fail create or start: QEMU
    pauses the guest on the write (io-error) and it simply stops
    answering.  The artifacts check does not cover it when VM_DIR is on
    another filesystem, such as a small root.  Returns (warnings, info).
    """
    import shutil as _sh

    from .target_config import ARTIFACTS_DIR

    dirs = [OVERLAYS]
    vms: list[VMInfo] = []
    for name in VMInfo.all_names():
        try:
            vm = VMInfo.load(name)
        except (VMNotFound, ValueError):
            continue
        vms.append(vm)
        dirs.append(vm.disk_dir_path)

    artifacts_dev = _st_dev(
        ARTIFACTS_DIR if ARTIFACTS_DIR.exists() else ARTIFACTS_DIR.parent
    )
    warnings: list[str] = []
    info: list[str] = []
    seen: set[int] = set()
    LOW_FREE_BYTES = 5 * 1024**3
    for d in dirs:
        dev = _st_dev(d)
        if dev is None or dev in seen:
            continue
        seen.add(dev)
        try:
            usage = _sh.disk_usage(d)
        except OSError:
            continue
        free_pct = usage.free / max(usage.total, 1) * 100
        if dev != artifacts_dev:
            info.append(
                f"disk: {format_bytes(usage.free)} free of "
                f"{format_bytes(usage.total)} ({free_pct:.0f}% free) on "
                f"the volume holding VM disks ({d})"
            )
        if usage.free < LOW_FREE_BYTES:
            warnings.append(
                f"low free disk for VMs: {format_bytes(usage.free)} under "
                f"{d} -- a guest whose disks there grow is paused when it "
                "fills; move VM_DIR or --disk-dir to a bigger filesystem"
            )
    for vm in vms:
        if not is_running(vm):
            continue
        state = run_state(vm)
        if state and state != "running":
            warnings.append(paused_hint(vm, state))
    return warnings, info


def _doctor_unlink(*paths: Path) -> tuple[bool, str]:
    """Remove orphan files, escalating to sudo when we don't own them.

    OVERLAYS and SOCKETS live inside root-owned VM_DIR, so a plain
    unlink() from an unprivileged `ltvm doctor --fix` raises
    PermissionError -- which nothing here caught, so the traceback
    aborted every remaining check (orphan disks, sockets, clusters,
    TAPs, hosts entries, disk usage).  _destroy_vm_artifacts already
    documents this hazard and falls back to `sudo rm -f`; doctor did
    not.  Returns (ok, error).
    """
    retry: list[Path] = []
    for f in paths:
        try:
            f.unlink(missing_ok=True)
        except PermissionError:
            retry.append(f)
        except OSError as e:
            return False, str(e)
    if retry:
        r = sudo_run(
            ["rm", "-f", *(str(f) for f in retry)],
            check=False,
            quiet=True,
        )
        if r.returncode != 0:
            return False, (r.stderr or "").strip() or "sudo rm failed"
    return True, ""


def _check_skill_links(
    fix: bool,
    repo_root: Path | None = None,
    home: Path | None = None,
) -> tuple[list[str], list[str], int]:
    """Report the agent-skill links, and with *fix* make the missing ones.

    `ltvm install` links them, so the hosts that need this check are the
    ones installed before the skills existed, or from a different
    checkout.  Returns (issue lines, repair notes, unfixable count).

    The links belong to the installed ltvm, so from any other checkout
    (a worktree) they are checked, and repaired, against that one.
    """
    from ltvm_pkg import host_setup_version as hsv
    from ltvm_pkg import skills

    installed = hsv.installed_script()
    root = repo_root or (
        installed.parent
        if installed is not None
        else skills.default_repo_root()
    )
    status = skills.link_status(root, home=home)
    issues: list[str] = []
    notes: list[str] = []
    failures = 0

    for where, names in sorted(status["blocked"].items()):
        issues.append(
            f"skills shadowed by a real directory: {' '.join(names)} in {where}"
        )
        if fix:
            # Whoever wrote that directory meant to; replacing it is
            # not a repair.
            notes.append("  NOT fixed: move it aside, then run `ltvm skills`")
            failures += 1

    if not status["missing"]:
        return issues, notes, failures

    for where, names in sorted(status["missing"].items()):
        issues.append(f"skills not linked: {' '.join(names)} -> {where}")
    if not fix:
        return issues, notes, failures

    try:
        skills.install_skills(root, home=home)
    except OSError as e:
        notes.append(f"  FAILED to link: {e}")
        return issues, notes, failures + len(status["missing"])

    still = skills.link_status(root, home=home)["missing"]
    for where, names in sorted(still.items()):
        notes.append(f"  FAILED to link: {' '.join(names)} -> {where}")
    failures += len(still)
    if not still:
        notes.append("  fixed: linked")
    return issues, notes, failures


def _check_completion(fix: bool) -> tuple[list[str], list[str], int]:
    """Report per-shell tab completion, and with *fix* (re)install it.

    `ltvm install` does this, so the hosts that need the check are the
    ones installed before a shell's support existed -- or before tab
    completion did -- plus anyone who installed zsh afterwards.  Shells
    the host does not have are not reported: a missing fish completion
    on a host without fish is not a problem.

    Returns (issue lines, repair notes, unfixable count).
    """
    from ltvm_pkg import shell_completion

    issues: list[str] = []
    notes: list[str] = []
    failures = 0

    advice = shell_completion.argcomplete_missing()
    if advice:
        # Nothing to fix per shell: without argcomplete there is no
        # shellcode to write for any of them.  One issue, one command.
        issues.append(f"tab completion needs argcomplete: {advice}")
        return issues, notes, failures

    broken = [
        r
        for r in shell_completion.status()
        if r.status in ("missing", "stale", "failed")
    ]
    for r in broken:
        if r.status == "failed":
            issues.append(f"tab completion ({r.shell}) unreadable: {r.detail}")
        else:
            issues.append(f"tab completion {r.status} for {r.shell}: {r.path}")
    if not broken or not fix:
        return issues, notes, failures

    for r in shell_completion.install(tuple(b.shell for b in broken)):
        if r.status in ("installed", "unchanged"):
            notes.append(f"  fixed: wrote {r.path}")
        elif r.status == "failed":
            notes.append(f"  FAILED to write {r.path}: {r.detail}")
            failures += 1
    if notes and failures == 0:
        notes.append("  open a new shell to pick it up")
    return issues, notes, failures


def _group_id(name: str) -> int | None:
    import grp

    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        return None


def _check_base_images_readable(fix: bool) -> tuple[int, int]:
    """Base images every VM user can read.  Returns (issues, failures)."""
    from .release_package import _base_images
    from .target_config import ARTIFACTS_DIR

    issues = failures = 0
    for target_dir in sorted(ARTIFACTS_DIR.glob("*/*")):
        for img in _base_images(target_dir):
            try:
                st = img.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o044 == 0o044:
                continue
            print(f"base image not readable by other users: {img}")
            issues += 1
            if not fix:
                continue
            try:
                chmod_regular(img, st.st_mode & 0o7777 | 0o044)
                print("  fixed: chmod go+r")
            except OSError as e:
                print(f"  FAILED: {e}")
                failures += 1
    return issues, failures


def _check_unprivileged_vms(
    shared_gid: int | None, fix: bool
) -> tuple[int, int]:
    """Say whether this user can run VMs without sudo.

    Only a host installed for it (VM_DIR in the ltvm group) counts a
    gap as an issue; on a classic install sudo is the expected path.
    Returns (issues, failures).
    """
    rd = rootless.readiness()
    if rd.ok:
        via = f"bridge helper {rd.helper}" if rd.helper else "socket_vmnet"
        print(f"unprivileged VMs: ready ({via})")
        return _check_base_images_readable(fix)
    try:
        installed = (
            shared_gid is not None and VM_DIR.stat().st_gid == shared_gid
        )
    except OSError:
        installed = False
    if not installed:
        cmd = "ltvm install" if is_macos() else "sudo ltvm install"
        print(f"unprivileged VMs: not set up -- `{cmd}` sets them up")
        return 0, 0
    for problem in rd.problems:
        print(f"unprivileged VMs unavailable: {problem}")
    return len(rd.problems), 0


def _check_disk_dirs(fix: bool) -> tuple[int, int]:
    """Data disks a VM names that are not there, and orphans in the
    --disk-dir directories VMs use.

    An orphan there is reported but never removed: the directory is the
    user's, and an older ltvm's destroy leaves a VM's disks in it.
    Returns (issues, failures).
    """
    issues = failures = 0
    dirs: set[Path] = set()
    names = set(VMInfo.all_names())
    for name in sorted(names):
        try:
            vm = VMInfo.load(name)
        except (VMNotFound, ValueError):
            continue
        if vm.disk_dir:
            dirs.add(vm.disk_dir_path)
        disks = vm.disk_paths() + vm.nvme_paths()
        if vm.disk_dir and disks and not vm.disk_dir_path.is_dir():
            print(f"missing disk dir: {name} ({vm.disk_dir}; not mounted?)")
            issues += 1
            continue
        for disk in disks:
            if not disk.exists():
                slot = disk.stem.removeprefix(f"{name}-")
                print(f"missing data disk: {name} {slot} ({disk})")
                issues += 1
    for directory in sorted(dirs):
        for disk in _disk_dir_files(directory):
            if re.sub(rf"{_DISK_IMAGE_SUFFIX}$", "", disk.stem) in names:
                continue
            size = disk.lstat().st_size // 1048576
            print(f"orphan disk: {disk} ({size}M)")
            issues += 1
            if fix:
                print(f"  NOT fixed: outside {OVERLAYS}; rm it by hand")
                failures += 1
    return issues, failures


def _check_vm_kernels(fix: bool) -> tuple[int, int]:
    """VMs whose recorded kernel is gone or was replaced (kernel_store):
    they boot a kernel their root image has no modules for, or not at
    all.  Never fixed: which way to go is the user's choice.
    Returns (issues, failures).
    """
    issues = failures = 0
    for name in sorted(VMInfo.all_names()):
        try:
            vm = VMInfo.load(name)
        except (VMNotFound, ValueError):
            continue
        problem = kernel_store.kernel_problem(vm)
        if problem is None:
            continue
        print(f"stale VM kernel: {name}: {problem}")
        issues += 1
        if fix:
            print(
                f"  NOT fixed: recreate {name}, or `ltvm vm set {name} "
                f"--current-kernel` and copy the new modules into it"
            )
            failures += 1
    return issues, failures


def _check_claims(fix: bool) -> tuple[int, int]:
    """The claims directory, and claims whose session has gone.

    A stale claim is not an issue -- the next claim takes it over --
    but --fix clears them.  Returns (issues, failures).
    """
    issues = failures = 0
    if not vm_claim.claims_dir_ok() and vm_claim.claims_dir_self_heals():
        # A pw-run container, or a fresh VM_DIR: the first claim does it.
        print(
            f"VM claims: {vm_claim.CLAIMS_DIR} not set up yet; the first "
            f"claim makes it mode {vm_claim.CLAIMS_DIR_MODE:o}, no root "
            "needed"
        )
        if fix:
            try:
                vm_claim.ensure_claims_dir(noninteractive=True)
                print(f"  fixed: set up {vm_claim.CLAIMS_DIR}")
            except (vm_claim.ClaimError, OSError) as e:
                print(f"  could not set up: {e}")
                failures += 1
    elif not vm_claim.claims_dir_ok():
        print(
            f"VM claims unavailable: {vm_claim.CLAIMS_DIR} missing or not "
            f"mode {vm_claim.CLAIMS_DIR_MODE:o}"
        )
        issues += 1
        if fix:
            try:
                vm_claim.ensure_claims_dir()
                print(f"  fixed: created {vm_claim.CLAIMS_DIR}")
            except (vm_claim.ClaimError, RuntimeError, SudoUnavailable) as e:
                print(f"  could not create: {e}")
                failures += 1
    for name, c in vm_claim.all_claims().items():
        if c.live():
            continue
        print(f"stale claim: {name} ({c.describe()})")
        if fix:
            vm_claim.forget(name)
            print("  fixed: cleared")
    return issues, failures


def _check_ssh_client_config(fix: bool) -> tuple[int, int]:
    """ssh must parse its client config, or no VM is reachable.

    Returns (issues, failures).
    """
    err = ssh_client_config_error(f"{SUBNET}.2")
    if err is None:
        return 0, 0
    print(f"ssh client config broken: {err}")
    if fix:
        print("  NOT fixed: doctor leaves ssh's own setup alone")
        return 1, 1
    return 1, 0


def _check_host_setup_version(fix: bool) -> tuple[int, int]:
    """Report the host setup version; with ``fix``, rerun install if behind
    and this is the installed ltvm.

    Returns (issues found, repairs that failed).
    """
    from . import host_setup_version as hsv

    rep = hsv.doctor_report()
    print(
        f"host setup version: {rep['recorded']} recorded in {rep['path']}, "
        f"{rep['current']} in this ltvm"
    )
    if not rep["stale"]:
        return 0, 0
    if not hsv.is_installed_copy():
        sudo = "" if is_macos() else "sudo "
        print(
            f"note: host setup is behind this checkout, but the installed "
            f"ltvm is {hsv.installed_script() or 'none'}, so doctor leaves "
            f"it (to install this one: {sudo}{hsv.this_script()} install)"
        )
        return 0, 0
    print(f"host setup is behind this ltvm: run {hsv.install_command()}")
    if not fix:
        return 1, 0
    from . import update_check

    repo = Path(__file__).resolve().parent.parent
    if update_check.run_install(repo) and not hsv.is_stale():
        print("  fixed: ran ltvm install")
        return 1, 0
    print(f"  FAILED: run {hsv.install_command()}")
    return 1, 1


def _unreadable_vm_taps(name: str) -> set[str]:
    """The TAPs a VM whose .info will not load may own.

    Counted from the raw NICS= line, which needs no NIC type to be known.
    """
    count = 0
    try:
        for line in (SOCKETS / f"{name}.info").read_text().splitlines():
            if line.startswith("NICS="):
                count = len([s for s in line[5:].split("|") if s])
    except OSError:
        pass
    return taps_for_vm(name, count)


def _check_macos_nesting_qemu(fix: bool) -> tuple[int, int]:
    if not hvf_el2_supported():
        return 0, 0
    binary = qemu_binary_for_arch("aarch64")
    if qemu_supports_hvf_vgic(binary):
        return 0, 0

    print(
        f"nested virtualization needs QEMU 11.1 or newer at {binary}; "
        "run `ltvm install --qemu` to install ltvm's macOS bundle from GitHub"
    )
    from .host_setup import install_qemu_macos_vhost, qemu_macos_users_own

    own = qemu_macos_users_own()
    if own is not None:
        print(f"  {own} is not one ltvm installed, so doctor leaves it")
        return 1, int(fix)
    if not fix:
        return 1, 0

    try:
        install_qemu_macos_vhost()
        if not qemu_supports_hvf_vgic(qemu_binary_for_arch("aarch64")):
            raise RuntimeError("selected QEMU is still missing or too old")
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"  FAILED to update macOS QEMU: {exc}")
        return 1, 1
    print("  fixed: installed QEMU with nesting support")
    return 1, 0


def _note_macos_suites() -> None:
    """Say what `ltvm suite queue` can do on this Mac."""
    from . import suite_fork

    problem = suite_fork.host_problem()
    if problem:
        print(f"note: suite queue boots every VM here, no forks: {problem}")
    else:
        print("note: suite queue forks its aarch64 VMs from templates here")


def _check_macos_qemu_release(fix: bool) -> tuple[int, int]:
    """Report a Mac whose aarch64 QEMU this ltvm has a newer one for."""
    from . import host_setup

    own = host_setup.qemu_macos_users_own()
    if own is not None and "LTVM_QEMU_PREFIX" not in os.environ:
        print(
            f"note: {own} is not one ltvm installed, so doctor leaves it "
            f"(`ltvm install --qemu` replaces it with ltvm's "
            f"{host_setup.QEMU_MACOS_VERSION})"
        )
        return 0, 0
    current = host_setup.qemu_macos_outdated()
    if current is None:
        return 0, 0
    print(
        f"QEMU for aarch64 guests is {current}; this ltvm installs "
        f"{host_setup.QEMU_MACOS_VERSION}: run `ltvm install --qemu`"
    )
    if not fix:
        return 1, 0
    try:
        host_setup.install_qemu_macos_vhost()
        if host_setup.qemu_macos_outdated() is not None:
            raise RuntimeError("the old one is still linked")
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"  FAILED to update macOS QEMU: {exc}")
        return 1, 1
    print(f"  fixed: installed ltvm's QEMU {host_setup.QEMU_MACOS_VERSION}")
    return 1, 0


def _print_lines(
    issues: list[str], notes: list[str], failures: int = 0
) -> tuple[int, int]:
    """Print what a check hands back as lines: each issue counts, no
    note does.  Returns (issues, failures).
    """
    for line in [*issues, *notes]:
        print(line)
    return len(issues), failures


def _remove_orphan(*paths: Path) -> int:
    """Remove an orphan's files and say how it went.  Returns failures."""
    ok, err = _doctor_unlink(*paths)
    if ok:
        print("  fixed: removed")
        return 0
    print(f"  FAILED to remove: {err}")
    return 1


def _check_vm_dir_modes(shared_gid: int | None, fix: bool) -> tuple[int, int]:
    """Socket + overlay dir perms: non-root `ltvm list`/`deploy`/`llmount`
    need read access.  A classic install leaves them root:root 0755; a
    shared one root:ltvm 3775, which lets the group run VMs unprivileged.

    Returns (issues, failures).
    """
    issues = 0
    for d in (SOCKETS, OVERLAYS):
        if d.exists():
            st = d.stat()
            mode = st.st_mode & 0o777
            if mode not in (0o755, 0o775):
                want = (
                    rootless.SHARED_DIR_MODE
                    if st.st_gid == shared_gid
                    else 0o755
                )
                print(f"tight perms: {d} is {oct(mode)} (want {oct(want)})")
                issues += 1
                if fix:
                    try:
                        d.chmod(want)
                        print(f"  fixed: chmod {want:o}")
                    except OSError as e:
                        print(f"  could not chmod: {e}")
    return issues, 0


def _check_info_modes(fix: bool) -> tuple[int, int]:
    """.info files should be 0644 so non-root callers can read VM state.

    Returns (issues, failures).
    """
    issues = 0
    for info in sorted(SOCKETS.glob("*.info")):
        try:
            st = info.lstat()
        except OSError:
            continue
        # Anyone in a shared group can plant a symlink here; a root
        # doctor must never chmod through one.
        if not stat.S_ISREG(st.st_mode):
            continue
        mode = st.st_mode & 0o777
        if mode != 0o644:
            print(f"tight perms: {info.name} is {oct(mode)} (want 0o644)")
            issues += 1
            if fix:
                try:
                    chmod_regular(info, 0o644)
                    print("  fixed: chmod 0644")
                except OSError as e:
                    print(f"  could not chmod: {e}")
    return issues, 0


def _check_vm_records(fix: bool) -> tuple[int, list[VMInfo], list[str]]:
    """Load every VM, and find those whose recorded QEMU is dead.

    A VM this ltvm cannot read -- a damaged .info, or one written by
    another ltvm with a NIC type this one does not know -- is reported
    and left alone, as `ltvm list` does.  Doctor stopping at the first
    one checked nothing else on the host.

    Returns (issues, the VMs that loaded, the names of the unreadable).
    """
    issues = 0
    unreadable: list[str] = []
    readable: list[VMInfo] = []
    for name in VMInfo.all_names():
        try:
            vm = VMInfo.load(name)
        except VMNotFound:
            continue
        except ValueError as e:
            print(f"unreadable VM state: {name} ({e}); not checked")
            issues += 1
            unreadable.append(name)
            continue
        readable.append(vm)
        if vm.pid > 0 and not is_running(vm):
            print(f"stale PID: {name} (pid {vm.pid} dead)")
            issues += 1
            if fix:
                vm.update_pid(0)
                print("  fixed: reset PID to 0")
    return issues, readable, unreadable


def _check_orphan_overlays(fix: bool) -> tuple[int, int]:
    """Root overlays of no VM; the repair takes their data disks along.

    Returns (issues, failures).
    """
    issues = failures = 0
    for overlay in sorted(OVERLAYS.glob("*.qcow2")):
        oname = overlay.stem
        if not (SOCKETS / f"{oname}.info").exists():
            size = overlay.stat().st_size // 1048576
            print(f"orphan overlay: {oname} ({size}M)")
            issues += 1
            if fix:
                failures += _remove_orphan(
                    overlay, *_disk_dir_files(OVERLAYS, oname)
                )
    return issues, failures


def _check_orphan_disks(fix: bool) -> tuple[int, int]:
    """Orphan data disks (overlay was removed but disks weren't, e.g.
    crash between cmd_create's overlay create and disk truncate, or
    the overlay was unlinked manually).

    Returns (issues, failures).
    """
    issues = failures = 0
    for disk in _disk_dir_files(OVERLAYS):
        stem = re.sub(rf"{_DISK_IMAGE_SUFFIX}$", "", disk.stem)
        if not stem:
            continue
        if (OVERLAYS / f"{stem}.qcow2").exists():
            continue
        if (SOCKETS / f"{stem}.info").exists():
            continue
        size = disk.lstat().st_size // 1048576
        print(f"orphan disk: {disk.name} ({size}M)")
        issues += 1
        if fix:
            failures += _remove_orphan(disk)
    return issues, failures


def _check_orphan_socket_files(fix: bool) -> tuple[int, int]:
    """Orphan socket-side files (.pid, .log, .qmp, .info.lock) whose
    matching .info file is gone.  These accumulate when cmd_destroy
    races with a crash, or when the user removes a .info by hand.

    Returns (issues, failures).
    """
    issues = failures = 0
    for ext in ("pid", "log", "qmp"):
        for f in sorted(SOCKETS.glob(f"*.{ext}")):
            # <vm>.watch.qmp is the same VM's second monitor (host_dump).
            owner = f.stem.removesuffix(".watch") if ext == "qmp" else f.stem
            if not (SOCKETS / f"{owner}.info").exists():
                print(f"orphan {ext}: {f.name}")
                issues += 1
                if fix:
                    failures += _remove_orphan(f)
    for f in sorted(SOCKETS.glob(".*.info.lock")):
        # Strip leading "." and trailing ".info.lock"
        bare = f.name[1 : -len(".info.lock")]
        if not (SOCKETS / f"{bare}.info").exists():
            print(f"orphan info lock: {f.name}")
            issues += 1
            if fix:
                failures += _remove_orphan(f)
    return issues, failures


def _check_shmrdmad(fix: bool) -> tuple[int, int]:
    """Running VMs whose shmrdmad is gone, or was replaced: their shmrdma
    device and shmnet NICs are dead until each VM restarts.  And a
    shmrdmad that an ltvm of other sources started, which keeps running
    until it is stopped.

    Returns (issues, failures).
    """
    try:
        shm = shmrdma.daemon(create=False)
    except (KeyError, OSError, RuntimeError):
        # a uid with no passwd entry (a container) has no daemon dir
        return 0, 0
    issues = failures = 0
    orphans = shmrdma.orphaned_vms(shm)
    if orphans:
        print(
            f"the shmrdmad {', '.join(orphans)} started against is gone: "
            f"restart them (`ltvm stop`, `ltvm start`) to bring it back"
        )
        issues += 1
    if shmrdma.outdated(shm):
        users = shmrdma.attached_vms(shm)
        print(
            f"shmrdmad (pid {shm.pid()}) was built from other sources than "
            f"this ltvm's"
            + (f"; in use by {', '.join(users)}" if users else "")
        )
        issues += 1
        if fix:
            try:
                print(f"  fixed: {shmrdma.renew_daemon()}")
            except (OSError, RuntimeError) as e:
                print(f"  not fixed: {e}")
                failures += 1
    return issues, failures


def _check_clusters(fix: bool) -> tuple[int, int]:
    """Cluster files referencing dead nodes.  A user can `ltvm destroy
    node` individually after a `cluster create`, leaving the .cluster
    file pointing at VMs that no longer exist.

    Returns (issues, failures).
    """
    issues = failures = 0
    for cname in ClusterInfo.all_names():
        try:
            cluster = ClusterInfo.load(cname)
        except (ClusterNotFound, RuntimeError) as e:
            if not isinstance(e, ClusterNotFound):
                print(f"corrupt cluster state: {cname}: {e}")
                issues += 1
            continue
        missing_nodes = cluster.missing()
        if cluster.orphaned():
            # Every node gone -- the cluster file is meaningless.
            print(f"orphan cluster: {cname} (all nodes destroyed)")
            issues += 1
            if fix:
                try:
                    gone = forget_if_gone(cname)
                    print(f"  fixed: {'removed' if gone else 'replaced'}")
                except (RuntimeError, OSError) as e:
                    print(f"  FAILED: {e}")
                    failures += 1
        elif missing_nodes:
            names = ", ".join(missing_nodes)
            print(f"degraded cluster: {cname} (missing nodes: {names})")
            issues += 1
            # No --fix for partial degradation: the user may want to
            # recreate the missing nodes manually.
    return issues, failures


def _stale_names(path: Path, in_use: dict[str, str]) -> Iterator[str]:
    """The VMs that are gone but still have an ltvm line in *path*,
    /etc/hosts or an ssh config.

    *in_use* is bridge_addresses.running_nics(): a VM of another VM
    directory has no record here, but its name is still its own.
    """
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        m = re.search(
            rf"{re.escape(MARKER)}:(\S+)$",
            line,
        )
        if m:
            name = m.group(1)
            if (
                not (SOCKETS / f"{name}.info").exists()
                and name not in in_use.values()
            ):
                yield name


def _check_hosts_file(in_use: dict[str, str], fix: bool) -> tuple[int, int]:
    """/etc/hosts entries of VMs that are gone.

    Returns (issues, failures).
    """
    issues = failures = 0
    for hname in _stale_names(HOSTS_FILE, in_use):
        print(f"stale hosts entry: {hname}")
        issues += 1
        if fix:
            # Delegate to the same atomic write path used
            # by `ltvm destroy` so concurrent doctor + create
            # races don't lose entries.
            unregister_ssh_name(hname)
            if f"{MARKER}:{hname}" in HOSTS_FILE.read_text():
                print("  FAILED: removing it needs root")
                failures += 1
            else:
                print("  fixed: removed from /etc/hosts")
    return issues, failures


def _check_hosts_dir(fix: bool) -> tuple[int, int]:
    """hosts.d entries of VMs that are gone.  Returns (issues, failures)."""
    issues = failures = 0
    for hname in rootless.hosts_entries():
        if (SOCKETS / f"{hname}.info").exists():
            continue
        print(f"stale hosts.d entry: {hname}")
        issues += 1
        if fix:
            try:
                rootless.remove_hosts_entry(hname)
                print(f"  fixed: removed from {rootless.HOSTS_DIR}")
            except OSError as e:
                print(f"  FAILED to remove: {e}")
                failures += 1
    return issues, failures


def _check_ssh_config(in_use: dict[str, str], fix: bool) -> tuple[int, int]:
    """The user's ssh config entries of VMs that are gone.

    Returns (issues, failures).
    """
    issues = 0
    _, ssh_dir = _real_user_ssh_dir()
    for sname in _stale_names(ssh_dir / "config", in_use):
        print(f"stale ssh config: {sname}")
        issues += 1
        if fix:
            unregister_ssh_name(sname)
            print("  fixed: removed ssh config")
    return issues, 0


def _live_taps(in_use: dict[str, str], unreadable: list[str]) -> set[str]:
    """Build the set of TAPs owned by running VMs -- mgmt TAP plus
    every extra-NIC TAP.  Anything under tap-* that isn't in
    this set (and is currently visible to `ip link`) is an
    orphan.
    """
    live_taps: set[str] = set(in_use)
    for name in unreadable:
        # Its QEMU may be running; never take its TAPs for orphans.
        live_taps |= _unreadable_vm_taps(name)
    for name in VMInfo.all_names():
        try:
            vm = VMInfo.load(name)
        except (VMNotFound, ValueError):
            continue
        if not is_running(vm):
            continue
        live_taps.add(vm.tap)
        for _idx, _nic, _tap, _mac in vm.extra_nics():
            live_taps.add(_tap)
    return live_taps


def _check_taps(
    in_use: dict[str, str], unreadable: list[str], fix: bool
) -> tuple[int, int]:
    """TAP devices of no running VM.  Returns (issues, failures).

    *unreadable*: the VMs _check_vm_records could not load.
    """
    try:
        r = run(["ip", "-o", "link", "show", "type", "tun"])
    except FileNotFoundError:
        # A host `ltvm install` has not set up: the other checks go on.
        print("note: no `ip` command (iproute2) here; TAPs not checked")
        return 0, 0
    if r.returncode != 0:
        return 0, 0
    issues = failures = 0
    live_taps = _live_taps(in_use, unreadable)
    for line in r.stdout.splitlines():
        m = re.search(r":\s*(tap-\S+?)[@:]", line)
        if not m:
            continue
        tap = m.group(1)
        if tap in live_taps:
            continue
        print(f"orphan TAP: {tap}")
        issues += 1
        if fix:
            # `ip link del` needs root, and doctor runs as the
            # user: without sudo this failed with "Operation
            # not permitted", capture_output swallowed the
            # message, and doctor still printed "fixed" and
            # counted the issue resolved.  Every other ip-link
            # call in the tree uses sudo_run.
            dr = sudo_run(
                ["ip", "link", "del", tap],
                check=False,
                quiet=True,
            )
            if dr.returncode == 0:
                print("  fixed: removed")
            else:
                err = (dr.stderr or "").strip()
                print(f"  FAILED to remove: {err or 'unknown error'}")
                failures += 1
    return issues, failures


def _check_macos_qemu(fix: bool) -> tuple[int, int]:
    """The Mac's QEMU for aarch64 guests.  Returns (issues, failures)."""
    found, failed = _check_macos_nesting_qemu(fix)
    if not found:
        # Not both: the fix is the same.
        found, failed = _check_macos_qemu_release(fix)
    return found, failed


def _note_export_host() -> None:
    """Say when this Linux host cannot run `ltvm target export`."""
    from ltvm_pkg import image_export

    if not image_export.x86_grub_packaged():
        print(f"note: {image_export.X86_GRUB_NOTE}; not checked")


def _check_subids() -> tuple[int, int]:
    """The user's ranges for rootless podman.  Returns (issues, failures)."""
    from . import host_subids

    return _print_lines(
        host_subids.doctor_report(getpass.getuser(), os.getuid()), []
    )


def _check_cpufreq(fix: bool) -> tuple[int, int]:
    """The host's cpufreq governor.  Returns (issues, failures)."""
    from ltvm_pkg import host_cpufreq

    return _print_lines(*host_cpufreq.doctor_report(fix))


def _check_ksm(fix: bool) -> tuple[int, int]:
    """The host's KSM settings.  Returns (issues, failures)."""
    from ltvm_pkg import host_ksm

    return _print_lines(*host_ksm.doctor_report(fix))


def _check_map_count(fix: bool) -> tuple[int, int]:
    """The host's vm.max_map_count.  Returns (issues, failures)."""
    from ltvm_pkg import host_map_count

    return _print_lines(*host_map_count.doctor_report(fix))


def _check_podman_machine() -> tuple[int, int]:
    """macOS: the podman machine's memory.  Returns (issues, failures)."""
    from . import host_setup

    return _print_lines(*host_setup.podman_machine_report())


def _check_build_volumes() -> tuple[int, int]:
    """macOS: what the build volumes inside the podman machine hold.

    Returns (issues, failures).
    """
    from . import build_volumes

    return _print_lines(*build_volumes.doctor_report())


def _check_storage() -> tuple[int, int]:
    """Hot and cold artifact storage ([storage] in /etc/ltvm.conf).

    Returns (issues, failures).
    """
    from .storage import doctor_report

    issues, notes = doctor_report()
    for line in [*notes, *issues]:
        print(line)
    return len(issues), 0


def _check_shmrdma_target(args: argparse.Namespace) -> tuple[int, int]:
    """--shmrdma [TARGET]: what the shmrdma family needs (shmrdma_req).

    Returns (issues, failures).
    """
    shm_target = getattr(args, "shmrdma", None)
    if not shm_target:
        return 0, 0
    target = shmrdma_req.resolve_target(
        shm_target,
        getattr(args, "kernel", None),
        getattr(args, "lustre_tree", None),
        getattr(args, "arch", None),
    )
    return shmrdma_req.doctor(target, args.fix)


def _check_vhost_net(fix: bool) -> tuple[int, int]:
    """vhost-net: the in-kernel datapath ltvm's virtio-net NICs use when
    QEMU can open /dev/vhost-net.  Returns (issues, failures).
    """
    from . import vhost_net

    vrep = vhost_net.doctor(fix, qemu_as_user=rootless.readiness().ok)
    for line in vrep.lines:
        print(line)
    return vrep.issues, vrep.failures


def _check_host_nics() -> tuple[int, int]:
    """The host NICs VMs may use.  Returns (issues, failures)."""
    from . import host_nics

    return _print_lines(*host_nics.doctor_lines())


def _run_checks(args: argparse.Namespace) -> Iterator[tuple[int, int]]:
    """Run the checks in order, yielding each one's (issues, failures).

    A repair changes what the checks after it see.  So each reads the
    host when its turn comes, and what several of them need is read
    before the first one that does.
    """
    fix = args.fix
    shared_gid = _group_id(rootless.GROUP)
    yield _check_vm_dir_modes(shared_gid, fix)
    yield _check_info_modes(fix)
    if not is_macos():
        yield _check_unprivileged_vms(shared_gid, fix)
    found, readable, unreadable = _check_vm_records(fix)
    yield found, 0
    yield whpx_report.doctor(readable), 0
    yield _check_orphan_overlays(fix)
    yield _check_orphan_disks(fix)
    yield _check_disk_dirs(fix)
    yield _check_vm_kernels(fix)
    yield _check_orphan_socket_files(fix)
    yield _check_shmrdmad(fix)
    yield _check_clusters(fix)

    # Running VMs of every VM directory: the host's names and TAPs are
    # theirs too.
    in_use = bridge_addresses.running_nics()
    yield _check_hosts_file(in_use, fix)
    yield _check_hosts_dir(fix)
    # Orphan TAP scan is Linux-only: macOS uses socket_vmnet (Unix
    # sockets, not TAP devices), and `ip` isn't on the PATH there --
    # without the gate this raised FileNotFoundError and aborted the
    # rest of the doctor checks.
    if not is_macos():
        yield _check_taps(in_use, unreadable, fix)

    if is_macos():
        print("note: `ltvm target export` needs a Linux host; not checked")
        yield _check_macos_qemu(fix)
        _note_macos_suites()
    else:
        _note_export_host()
    yield _print_lines(_check_export_tools(), [])
    yield _check_claims(fix)
    yield _check_ssh_client_config(fix)
    yield _print_lines(*_check_skill_links(fix))
    yield _print_lines(*_check_completion(fix))
    if sys.platform.startswith("linux") and os.getuid() != 0:
        yield _check_subids()
    yield _check_cpufreq(fix)
    yield _check_ksm(fix)
    yield _check_map_count(fix)

    # Disk-usage probe.  Always prints the info line so the user has a
    # capacity reference; counts as an issue only when free space is
    # under the threshold.  No --fix here: cleanup is opinionated, the
    # remedy is `ltvm clean`.
    disk_warnings, disk_info = _check_artifacts_disk_usage()
    yield _print_lines(disk_warnings, [] if disk_info is None else [disk_info])
    yield _print_lines(*_check_vm_disk_usage())
    yield _check_podman_machine()
    yield _check_build_volumes()
    yield _check_storage()

    yield _check_ssh_config(in_use, fix)
    yield _check_shmrdma_target(args)
    if not is_macos():
        yield _check_vhost_net(fix)
        yield _check_host_nics()
    yield _check_host_setup_version(fix)


def _doctor_checks(args: argparse.Namespace) -> tuple[int, int]:
    """Run every check, printing what each finds.

    Returns (issues found, repairs that failed).
    """
    issues = 0
    # Counts repairs that were attempted and did not work, so --fix
    # can't claim "found and fixed" for something still broken.
    fix_failures = 0
    for found, failed in _run_checks(args):
        issues += found
        fix_failures += failed
    return issues, fix_failures


def cmd_doctor(args: argparse.Namespace) -> int:
    if getattr(args, "json", False):
        from .cli.util import _stdout_to_stderr

        # What a repair runs (install, a build) prints to fd 1.
        report = io.StringIO()
        with _stdout_to_stderr(True), redirect_stdout(report):
            issues, fix_failures = _doctor_checks(args)
        print(
            json.dumps(
                {
                    "issues": issues,
                    "fix": bool(args.fix),
                    "fix_failures": fix_failures,
                    "report": report.getvalue().splitlines(),
                },
                indent=2,
            )
        )
        unfixed = fix_failures if args.fix else issues
        return EXIT_ERROR if unfixed else EXIT_OK

    issues, fix_failures = _doctor_checks(args)
    if issues == 0:
        print("no issues found")
        return EXIT_OK
    print("---")
    if args.fix:
        if fix_failures:
            print(f"{issues} issue(s) found, {fix_failures} could not be fixed")
            return EXIT_ERROR
        print(f"{issues} issue(s) found and fixed")
        return EXIT_OK
    print(f"{issues} issue(s) found")
    # Offer to fix interactively when a human is at the terminal.
    # CI/non-tty callers still get the old "run with --fix" hint +
    # non-zero exit so they can gate on it.
    from .update_check import _is_interactive

    if _is_interactive():
        try:
            resp = input("Fix them now? [y/N] ").strip().lower()
        except EOFError:
            resp = ""
        if resp in ("y", "yes"):
            print("---")
            return cmd_doctor(
                argparse.Namespace(**(vars(args) | {"fix": True}))
            )
    else:
        print("run with --fix to clean up")
    # Non-zero exit so CI scripts running `ltvm doctor` can detect
    # orphans without parsing stdout.  --fix path still returns 0
    # because the issues were resolved.
    return EXIT_ERROR
