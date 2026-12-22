"""The WHPX side of memory snapshots (mem_snapshot).

What a Windows QEMU's saved state depends on, the checks that a running
one can be saved and a stopped one restored, and staging RAM files on a
Windows drive when the snapshot directory is on WSL storage.
"""

from __future__ import annotations

import contextlib
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    disk_floor,
    disk_reserve,
    host_dump,
    mem_snapshot,
    qemu_run,
    whpx,
    whpx_launch,
    whpx_qmp,
)
from . import mem_snapshot_qmp as qmp
from .mem_snapshot import SnapshotError
from .vm_state import VMInfo

# The balloon device id in page_reporting.DEVICE.
_BALLOON = "balloon0"

# -- configuration and refusals ------------------------------------------


def effective(vm: VMInfo) -> dict[str, Any]:
    """The WHPX part of mem_snapshot.effective_of."""
    return {
        "machine": whpx.machine(vm, whpx.file_ram_dir()),
        "accel": whpx.accel(disable_nesting=vm.disable_nesting, arch=vm.arch),
    }


def _machine_signature(machine: str) -> tuple[tuple[str, ...], str]:
    if machine in ("q35,accel=kvm", "q35,accel=tcg"):
        machine = "q35"
    model, *options = machine.split(",")
    ram_id = "mach-virt.ram" if model.startswith("virt") else "pc.ram"
    ordered = [model]
    for option in options:
        key, _, value = option.partition("=")
        if key == "memory-backend":
            ram_id = value
        else:
            ordered.append(option)
    return tuple(ordered), ram_id


def same_effective(key: str, here: Any, was: Any) -> bool:
    """Whether two values of an effective() key load the same state."""
    if key == "machine" and isinstance(was, str) and isinstance(here, str):
        return _machine_signature(here) == _machine_signature(was)
    return bool(here == was)


def unsupported(vm: VMInfo) -> list[str]:
    """Why *vm*'s state cannot be saved, if it cannot."""
    why = []
    if not whpx.uses_tcg(vm.arch) and "snapshot=off" in whpx.accel(
        disable_nesting=vm.disable_nesting
    ).split(","):
        why.append("a whpx guest with snapshots disabled in accel_options")
    if vm.shmrdma:
        why.append(
            "a shmrdma device (Windows shared section, state in shmrdmad)"
        )
    on_switch = [str(n) for n in vm.nics if n.on_switch]
    if on_switch:
        why.append(
            f"shmrdmad NICs {', '.join(on_switch)} (Windows shared section, "
            f"state in shmrdmad)"
        )
    if vm.p2pmem and vm.shared_ram:
        why.append("--p2pmem (ivshmem on shared memory)")
    passthrough = [str(n) for n in vm.nics if n.type == "passthrough"]
    if passthrough:
        why.append(f"passthrough NICs {', '.join(passthrough)} (vfio)")
    if vm.ost_pi:
        why.append(
            "--ost-pi (QEMU saves an NVMe disk only without a namespace "
            "device of its own)"
        )
    if vm.nvme_sizes:
        build = mem_snapshot.qemu_build(platform(vm))
        if mem_snapshot._version(build) < mem_snapshot.NVME_SAVE_QEMU:
            why.append("local NVMe disks (QEMU before 11.1 cannot save them)")
    return why


# -- the QEMU build ------------------------------------------------------


def platform(vm: VMInfo) -> str:
    """The manifest's name for the QEMU that runs *vm*."""
    if whpx.uses_tcg(vm.arch):
        return f"{whpx.BACKEND}-{vm.arch}"
    return whpx.BACKEND


def qemu_binary(platform: str) -> str:
    return whpx.qemu_binary(platform.removeprefix(f"{whpx.BACKEND}-"))


def running_problems(
    vm: VMInfo, expected: dict[str, Any], version: str
) -> list[str]:
    """Why the selected Windows QEMU, whose version line is *version*,
    could not restore what the running one saves."""
    match = mem_snapshot._VERSION_RE.search(version)
    if not match:
        return [
            f"{vm.name}: cannot verify the selected Windows QEMU: {version}"
        ]
    out = []
    try:
        info = qmp.default_qmp(vm, "query-version")
        v = info["qemu"]
        if not whpx.uses_tcg(vm.arch) and not _machine_property(
            vm, "whpx-snapshot"
        ):
            if _machine_property(vm, "whpx-guest-pmu"):
                out.append(
                    f"{vm.name}: WHPX cannot save the guest performance monitor; "
                    "restart with snapshot=on in accel_options"
                )
            else:
                out.append(f"{vm.name}: WHPX snapshot mode is unavailable")
        if whpx.running_accel(vm) != expected["accel"]:
            out.append(
                f"{vm.name}: WHPX accelerator settings changed; "
                "stop and start it first"
            )
        if whpx.running_machine(vm) != expected["machine"]:
            out.append(
                f"{vm.name}: WHPX machine changed; stop and start it first"
            )
        devices = qmp.default_qmp(
            vm, "qom-list", {"path": "/machine/peripheral"}
        )
        balloon = any(device["name"] == _BALLOON for device in devices)
        if balloon != expected["page_reporting"]:
            out.append(
                f"{vm.name}: page_reporting changed since QEMU started; "
                "stop and start it first"
            )
    except (RuntimeError, OSError, KeyError, TypeError) as e:
        out.append(f"{vm.name}: cannot verify its running QEMU: {e}")
        return out
    running = (v.get("major"), v.get("minor"), v.get("micro"))
    package = version[match.end() :].strip().removeprefix("(").removesuffix(")")
    if running != tuple(int(x) for x in match.groups()):
        out.append(
            f"{vm.name}: runs QEMU {'.'.join(map(str, running))}, but "
            f"{match.group(0)} is installed; stop and start it first"
        )
    elif info.get("package", "") != package:
        out.append(
            f"{vm.name}: Windows QEMU build changed; stop and start it first"
        )
    return out


def _machine_property(vm: VMInfo, name: str) -> Any:
    return qmp.default_qmp(
        vm, "qom-get", {"path": "/machine", "property": name}
    )


def bundle_problems(builds: dict[str, str], build_id: str) -> list[str]:
    """Why *builds*, the version lines by platform, do not identify the
    Windows QEMU bundle."""
    windows = [b for p, b in builds.items() if p.startswith(whpx.BACKEND)]
    if build_id and all(b.endswith(f" {build_id})") for b in windows):
        return []
    return [
        "the Windows QEMU bundle must carry a matching build-id in LTVM-QEMU and --version"
    ]


def build_id_problems(saved: str) -> list[str]:
    selected = whpx.qemu_build_id()
    if saved == selected:
        return []
    return [
        "Windows QEMU build-id changed since the snapshot: "
        f"{saved} -> {selected or 'missing'}"
    ]


# -- staging RAM files ---------------------------------------------------


def file_args(path: Path) -> dict[str, Any]:
    """The QMP arguments that migrate to or from *path*."""
    return {
        "channels": [
            {
                "channel-type": "main",
                "addr": {
                    "transport": "file",
                    "filename": whpx.win_path(path.resolve()),
                    "offset": 0,
                },
            }
        ]
    }


def _needs_staging(vm: VMInfo, path: Path) -> bool:
    if not vm.backend:
        return False
    try:
        whpx.win_path(path.resolve())
    except whpx.WhpxError:
        return True
    return False


def _stage_paths(
    stack: contextlib.ExitStack,
    vms: list[VMInfo],
    ram: dict[str, Path],
    floor: int,
    size: Callable[[VMInfo], int],
) -> dict[str, Path]:
    """Where QEMU reads or writes each RAM file of *ram*: a reserved
    temporary directory in the store for one Windows cannot open. *stack*
    removes the directory and the reservation."""
    staged = [vm for vm in vms if _needs_staging(vm, ram[vm.name])]
    if not staged:
        return ram
    reservation = f"snapshot-ram:{secrets.token_hex(8)}"
    stack.callback(disk_reserve.forget, reservation)
    directory = Path(
        stack.enter_context(
            tempfile.TemporaryDirectory(prefix=".snapshot-", dir=whpx.store())
        )
    )
    need = sum(size(vm) for vm in staged)
    store = directory.parent
    room = disk_reserve.admit(
        floor,
        disk_reserve.Machine(
            reservation, (reservation,), store, 0, store, 0, directory, need
        ),
    )
    if room is not None and not room.ok:
        raise SnapshotError(
            f"not enough space for WHPX RAM staging in {store}: it needs "
            f"up to {disk_floor.fmt(need)}; {room.reason} (--disk-floor)"
        )
    return {**ram, **{v.name: directory / ram[v.name].name for v in staged}}


def _transfer(src: dict[str, Path], dst: dict[str, Path]) -> None:
    errors = mem_snapshot._parallel(
        [(path, dst[name]) for name, path in src.items() if path != dst[name]],
        lambda pair: shutil.copyfile(*pair),
    )
    if errors:
        raise SnapshotError("cannot stage WHPX RAM: " + "; ".join(errors))


class Stage:
    """Where the QEMUs being saved write their RAM (`paths`).

    Once the guests run again, finish() moves the staged files to the
    snapshot. abort() drops them; it does nothing after finish().
    """

    def __init__(self, ram: dict[str, Path]) -> None:
        self.ram = ram
        self.paths = ram
        self._stack = contextlib.ExitStack()

    def finish(self, timings: dict[str, float]) -> None:
        t0 = time.monotonic()
        with self._stack:
            _transfer(self.paths, self.ram)
        if self.paths != self.ram:
            timings["ram_copy_s"] = round(time.monotonic() - t0, 2)

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self._stack.close()


def stage_save(vms: list[VMInfo], ram: dict[str, Path], floor: int) -> Stage:
    stage = Stage(ram)
    with contextlib.ExitStack() as stack:
        stage.paths = _stage_paths(
            stack, vms, ram, floor, mem_snapshot._ram_bytes
        )
        stage._stack = stack.pop_all()
    return stage


# -- restore -------------------------------------------------------------


def restore_ready() -> None:
    """Check what every WHPX restore needs from the host."""
    try:
        if reason := whpx.host_problem():
            raise whpx.WhpxError(reason)
        whpx.ensure_qemu()
        if reason := whpx.qemu_tls_problem():
            raise whpx.WhpxError(reason)
    except (OSError, whpx.WhpxError) as exc:
        raise SnapshotError(
            f"WHPX restore launch prerequisites failed: {exc}"
        ) from exc


def _check_monitors(vm: VMInfo, ports: set[int]) -> None:
    """Refuse *vm* when a QMP port it will use is in *ports* (another
    restored VM's) or belongs to something else. Adds its ports."""
    active = qemu_run.is_running(vm)
    monitors = [False] if host_dump.kdump_wanted(vm) else [False, True]
    for watch in monitors:
        addr = whpx.monitor_address(vm, watch=watch)
        if addr.port in ports:
            raise whpx.WhpxError(f"restore requests QMP port {addr.port} twice")
        ports.add(addr.port)
        if not whpx._listening(addr.port, timeout=0.1):
            continue
        if not active or (watch and not host_dump.booted_with(vm)):
            raise whpx.WhpxError(f"QMP port {addr.port} is occupied")
        # The live watcher holds its connection, so query only the main monitor.
        if watch:
            continue
        with contextlib.closing(host_dump.Qmp(addr, timeout=2)) as conn:
            if conn.execute("query-name", timeout=2).get("name") != vm.name:
                raise whpx.WhpxError(
                    f"QMP port {addr.port} belongs to another guest"
                )


def _prepare_launches(vms: list[VMInfo]) -> dict[str, whpx_launch.Launch]:
    """Show that every WHPX VM of *vms* can start, before any stops."""
    plans = {}
    ports: set[int] = set()
    accelerators = set()
    for vm in vms:
        if not vm.backend:
            continue
        try:
            plan = whpx_launch.prepare(vm)
            qemu_run._prepare_log(vm)
            _check_monitors(vm, ports)
            creds = whpx_qmp.create_credentials(vm.socket_path)
            try:
                whpx_qmp.object_arg(creds)
            finally:
                whpx_qmp.remove_credentials(vm.socket_path, creds.name)
            plans[vm.name] = plan
            if not whpx.uses_tcg(vm.arch) and plan.accel not in accelerators:
                whpx.check_snapshot_mode(plan.accel)
                accelerators.add(plan.accel)
        except (
            RuntimeError,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            SystemExit,
        ) as exc:
            raise SnapshotError(
                f"{vm.name}: restore launch prerequisites failed: {exc}"
            ) from exc
    try:
        with whpx.network_launch():
            whpx.ensure_network()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise SnapshotError(
            f"WHPX network unavailable before restore: {exc}"
        ) from exc
    return plans


@dataclass
class Restore:
    """A checked restore: each WHPX VM's launch plan and the RAM files
    to load. A context manager that drops the staged files."""

    plans: dict[str, whpx_launch.Launch]
    ram: dict[str, Path]
    paths: dict[str, Path]
    started: float
    copy_s: float
    _stack: contextlib.ExitStack

    def __enter__(self) -> Restore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self._stack.__exit__(*exc)

    def check_room(self, vms: list[VMInfo]) -> None:
        """Check all RAM backing on each volume after the old QEMUs have
        stopped."""
        requests = {}
        volumes: dict[int | Path, tuple[Path, int]] = {}
        for vm in vms:
            plan = self.plans.get(vm.name)
            if plan is None or plan.ram_dir is None:
                continue
            path = plan.ram_dir
            need = whpx.ram_file_bytes(vm.mem)
            requests[vm.name] = (path, need)
            device = disk_floor.device_of(path) or path
            probe, total = volumes.get(device, (path, 0))
            volumes[device] = (probe, total + need)
        if not requests:
            return
        directory = disk_reserve.reserve_dir()
        with disk_reserve.host_lock(directory):
            for path, need in volumes.values():
                if problem := whpx.ram_disk_shortfall(path, need):
                    raise SnapshotError(
                        f"cannot restore WHPX RAM: {problem[0]}"
                    )
            room = whpx_launch.ram_room(directory, requests)
            if room is not None and not room.ok:
                raise SnapshotError(f"cannot restore WHPX RAM: {room.reason}")

    def record(self, timings: dict[str, float]) -> None:
        if self.paths != self.ram:
            timings["ram_copy_s"] = round(self.copy_s, 2)
            timings["total_s"] = round(time.monotonic() - self.started, 2)


def prepare_restore(
    vms: list[VMInfo], ram: dict[str, Path], floor: int
) -> Restore:
    """Check that the WHPX VMs of *vms* can start and stage their RAM
    files, before anything is stopped."""
    plans = _prepare_launches(vms)
    t0 = time.monotonic()
    with contextlib.ExitStack() as stack:
        paths = _stage_paths(
            stack, vms, ram, floor, lambda vm: ram[vm.name].stat().st_size
        )
        _transfer(ram, paths)
        return Restore(
            plans, ram, paths, t0, time.monotonic() - t0, stack.pop_all()
        )


def restore(
    manifest: dict[str, Any], vms: list[VMInfo], wait_seconds: int
) -> dict[str, float]:
    """mem_snapshot._restore for WHPX VMs."""
    where = mem_snapshot.snapshot_dir(
        manifest["kind"], manifest["name"], manifest["tag"]
    )
    ram = {vm.name: where / manifest["nodes"][vm.name]["ram"] for vm in vms}
    try:
        with prepare_restore(vms, ram, disk_floor.floor_of({})) as staged:
            timings = mem_snapshot._restore(manifest, vms, wait_seconds, staged)
        staged.record(timings)
    except OSError as e:
        raise SnapshotError(f"restore failed: {e}") from e
    return timings
