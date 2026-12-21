"""Memory snapshots of a cluster or one VM: RAM, devices and disks.

A snapshot pauses every node, saves each one's RAM and device state to a
file (QMP migrate), takes an internal snapshot of its qcow2 root overlay
and copies its raw data disks, then resumes them all.  A restore kills
the nodes, puts the disks back, starts each QEMU with ``-incoming``,
loads its RAM, and resumes them all together.  Nothing a restore does
consumes the snapshot, so one can be restored any number of times.
The QMP sequencing is in mem_snapshot_qmp; the design and its reasons
are in docs/CLUSTER_SNAPSHOTS.md.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import disk_floor, disk_reserve, p2pmem, whpx
from . import mem_snapshot_qmp as qmp
from .vm_state import (
    OVERLAYS,
    QEMU_IMG,
    ClusterInfo,
    VMInfo,
    VMNotFound,
    qemu_binary_for_arch,
)

if TYPE_CHECKING:
    from .qemu_run import WhpxLaunch

FORMAT = 1
MANIFEST = "manifest.json"
PARTIAL = ".partial"  # staging is ".<tag>.partial", which no tag can name
CLUSTER = "cluster"
VM = "vm"

# A RAM file is a few GB; 10 minutes covers a slow disk on a busy host.
SAVE_TIMEOUT = 600.0
LOAD_TIMEOUT = 600.0

_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# .info fields that change on every start or deploy, or only describe
# who made the VM or where on the host its QEMU runs; everything else
# shapes QEMU or the guest and must match for a restore.
_VOLATILE = frozenset(
    {
        "pid",
        "backend_pid",
        "backend_qmp_tls",
        "backend_qmp_port",
        "whpx_shm_client",
        "whpx_shm_pipe",
        "last_boot",
        "last_deploy",
        "build_path",
        "kver",
        "pin_cpus",
        "l3_bind",
        "l3_cpus",
        "shm_sockets",
        "shm_daemon",
        "owner_id",
        "creator",
    }
)
# Written back on restore: the disks now hold that deploy.
_DEPLOY = ("last_deploy", "build_path", "kver")
# The .cluster fields a deploy records.
_CLUSTER_DEPLOY = ("ip_family", "ost_count", "fstype", "mdt_placement")


class SnapshotError(Exception):
    """A refusal or failure, with the message to print."""


def root(*, backend: str = "") -> Path:
    override = os.environ.get("LTVM_SNAPSHOT_DIR")
    if override:
        return Path(override)
    base = whpx.store() if backend == whpx.BACKEND else OVERLAYS
    return base / "snapshots"


def scope_dir(kind: str, name: str, *, backend: str = "") -> Path:
    return root(backend=backend) / f"{kind}-{name}"


def _scope_dirs(kind: str, name: str) -> tuple[Path, ...]:
    return tuple(
        dict.fromkeys(
            scope_dir(kind, name, backend=backend)
            for backend in ("", whpx.BACKEND)
        )
    )


def snapshot_dir(kind: str, name: str, tag: str) -> Path:
    dirs = [d / tag for d in _scope_dirs(kind, name)]
    existing = [d for d in dirs if d.exists()]
    if len(existing) > 1:
        raise SnapshotError(
            f"snapshot {tag!r} is in both stores. "
            "Set LTVM_SNAPSHOT_DIR to the store you want to use."
        )
    return existing[0] if existing else dirs[0]


def check_tag(tag: str) -> None:
    if not _TAG_RE.match(tag):
        raise SnapshotError(
            f"bad snapshot tag {tag!r}: use letters, digits, '.', '_' "
            f"and '-', starting with a letter or digit, at most 64"
        )


def default_tag() -> str:
    return time.strftime("snap-%Y%m%d-%H%M%S")


# -- configuration -------------------------------------------------------


def config_of(vm: VMInfo) -> dict[str, Any]:
    """The fields of *vm* a restore needs unchanged, as JSON values."""
    out: dict[str, Any] = {}
    for f in dataclasses.fields(VMInfo):
        if f.name in _VOLATILE:
            continue
        value = getattr(vm, f.name)
        if f.name == "nics":
            value = [str(n) for n in value]
        out[f.name] = value
    return out


def effective_of(vm: VMInfo) -> dict[str, Any]:
    """What the host's settings, not the .info, put on the QEMU command
    line in ways a migration stream depends on."""
    from . import host_dump, page_reporting
    from .vm_state import qemu_machine_for_arch

    windows = vm.backend == whpx.BACKEND
    features = whpx.qemu_features() if windows else frozenset()
    result = {
        "machine": (
            whpx.machine(vm, features, whpx.file_ram_dir(features))
            if windows
            else qemu_machine_for_arch(vm.arch or "x86_64")
        ),
        "page_reporting": page_reporting.wanted(vm),
        "kdump": host_dump.kdump_wanted(vm),
    }
    if windows:
        result["accel"] = whpx.accel(
            disable_nesting=vm.disable_nesting, arch=vm.arch
        )
    return result


def _whpx_machine_signature(machine: str) -> tuple[tuple[str, ...], str]:
    if machine in ("q35,accel=kvm", "q35,accel=tcg"):
        machine = "q35"
    model, *options = machine.split(",")
    ram_id = {"q35": "pc.ram", "virt": "mach-virt.ram"}.get(model, "")
    ordered = [model]
    for option in options:
        key, _, value = option.partition("=")
        if key == "memory-backend":
            ram_id = value
        else:
            ordered.append(option)
    return tuple(ordered), ram_id


def config_changes(saved: dict[str, Any], vm: VMInfo) -> list[str]:
    """What differs between the snapshot's record of a node and *vm* now."""
    now = config_of(vm)
    changes = []
    for key in sorted((set(saved) | set(now)) - _VOLATILE):
        if (
            key == "backend_store"
            and vm.backend == whpx.BACKEND
            and not saved.get(key)
        ):
            # An older record obtained the overlay directory from the host.
            continue
        if key not in saved:
            # A field newer than the snapshot: fine at its default.
            default = _field_default(key)
            if now[key] == default:
                continue
        if saved.get(key) != now.get(key):
            changes.append(f"{key}: {saved.get(key)!r} -> {now.get(key)!r}")
    return changes


def _field_default(name: str) -> Any:
    for f in dataclasses.fields(VMInfo):
        if f.name != name:
            continue
        if f.default is not dataclasses.MISSING:
            return f.default
        if f.default_factory is not dataclasses.MISSING:
            value = f.default_factory()
            return [str(n) for n in value] if name == "nics" else value
    return None


# -- refusals ------------------------------------------------------------


def unsupported(vm: VMInfo) -> list[str]:
    """Why *vm*'s state cannot be saved by this version, if it cannot."""
    why = []
    windows = vm.backend == whpx.BACKEND
    features = whpx.qemu_features() if windows else frozenset()
    if windows and not whpx.uses_tcg(vm.arch):
        if "snapshot" not in features:
            why.append(
                "a whpx guest whose Windows QEMU lacks the snapshot feature"
            )
        elif "snapshot=off" in whpx.accel(
            disable_nesting=vm.disable_nesting
        ).split(","):
            why.append("a whpx guest with snapshots disabled in accel_options")
    transport = "Windows shared section" if windows else "vhost-user"
    if vm.shmrdma:
        why.append(f"a shmrdma device ({transport}, state in shmrdmad)")
    on_switch = [str(n) for n in vm.nics if n.on_switch]
    if on_switch:
        why.append(
            f"shmrdmad NICs {', '.join(on_switch)} ({transport}, state in shmrdmad)"
        )
    if vm.p2pmem:
        if not windows or vm.shared_ram:
            why.append("--p2pmem (ivshmem on shared memory)")
        elif "ivshmem-plain" not in features:
            why.append("--p2pmem (Windows QEMU lacks ivshmem-plain)")
    passthrough = [str(n) for n in vm.nics if n.type == "passthrough"]
    if passthrough:
        why.append(f"passthrough NICs {', '.join(passthrough)} (vfio)")
    if vm.nvme_sizes or vm.ost_pi:
        why.append("local NVMe disks (QEMU's NVMe device cannot migrate)")
    return why


def host_problems() -> list[str]:
    """Why this host cannot take or restore memory snapshots.

    The QEMUs, the snapshot files and the disks they replace must all
    belong to the user: a root QEMU writes its RAM file 0600 as root,
    and on a classic host the overlays directory is root's.
    """
    from . import rootless
    from .host_setup import is_macos

    if is_macos():
        return ["memory snapshots are not supported on macOS hosts yet"]
    if os.geteuid() == 0:
        return ["run memory snapshots as the VMs' owner, not under sudo"]
    if not rootless.ready():
        return [
            "memory snapshots need a host set up for VMs without sudo "
            "(sudo ltvm install); see ltvm doctor"
        ]
    return []


def run_state(vm: VMInfo) -> str | None:
    from .vm_commands import run_state as _run_state

    return _run_state(vm)


def refusals(vms: list[VMInfo], *, single: bool) -> list[str]:
    """Every reason the snapshot of *vms* is refused, one line each."""
    from .qemu_run import _cluster_nodes, is_running

    out = host_problems()
    clustered = _cluster_nodes() if single else set()
    names = {vm.name for vm in vms}
    for vm in vms:
        for why in unsupported(vm):
            out.append(f"{vm.name}: {why}")
        if not is_running(vm):
            out.append(f"{vm.name}: not running")
        else:
            state = run_state(vm)
            if state != "running":
                out.append(
                    f"{vm.name}: QEMU reports {state or 'no answer'}, not "
                    f"running; resume it (or wait for whoever paused it)"
                )
        if single and vm.name in clustered:
            out.append(
                f"{vm.name}: is a cluster node, and restoring it alone "
                f"would rewind it under its peers; use ltvm cluster "
                f"snapshot"
            )
        elif single and (vm.share_disks or vm.disks_from):
            out.append(
                f"{vm.name}: shares its data disks with a failover "
                f"partner; snapshot the cluster instead"
            )
        if vm.disks_from and vm.disks_from not in names:
            out.append(
                f"{vm.name}: attaches the disks of {vm.disks_from}, "
                f"which is not in the snapshot"
            )
    return out


# -- disks ---------------------------------------------------------------


def data_disks(vms: list[VMInfo]) -> list[tuple[str, Path]]:
    """(owner, path) of each data disk the nodes open, once each.

    A failover partner opens its primary's disks, so they are saved
    once, under the primary's name.
    """
    seen: set[Path] = set()
    out = []
    for vm in vms:
        if vm.disks_from:
            continue
        for path in vm.disk_paths():
            if path not in seen:
                seen.add(path)
                out.append((vm.name, path))
    return out


def _copy(src: Path, dst: Path, *, sparse: bool) -> None:
    """Copy *src* to *dst*, keeping holes (or not), reflinked where the
    filesystem can."""
    if sparse and whpx.copy_snapshot_disk(src, dst):
        return
    r = subprocess.run(
        [
            "cp",
            "--reflink=auto",
            f"--sparse={'always' if sparse else 'never'}",
            str(src),
            str(dst),
        ],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise SnapshotError(
            f"copy {src} -> {dst} failed: {(r.stderr or '').strip()}"
        )


def _put_back(copy: Path, disk: Path, *, sparse: bool) -> None:
    """Replace *disk* with a copy of the snapshot's *copy*, keeping the
    disk's owner, and never leaving it half written."""
    tmp = disk.with_name(f".{disk.name}.restore")
    try:
        st = disk.stat()
    except FileNotFoundError:
        st = None
    tmp.unlink(missing_ok=True)
    try:
        _copy(copy, tmp, sparse=sparse)
        if st is not None:
            os.chmod(tmp, st.st_mode & 0o7777)
            if os.geteuid() == 0:
                os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, disk)
    finally:
        tmp.unlink(missing_ok=True)


def _qemu_img(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [QEMU_IMG, *args], capture_output=True, text=True, check=False
    )


def overlay_tags(vm: VMInfo) -> set[str]:
    from .vm_commands import _parse_snapshot_tags

    r = _qemu_img(["snapshot", "-l", "-U", str(vm.overlay_path)])
    return _parse_snapshot_tags(r.stdout or "")


def du(path: Path) -> int:
    """Bytes the files under *path* hold on disk."""
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_blocks * 512
        except OSError:
            continue
    return total


def _parallel(items: Iterable[Any], fn: Callable[[Any], Any]) -> list[str]:
    """fn(item) on its own thread for each item; the failures' messages."""
    items = list(items)
    if not items:
        return []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=min(16, len(items))) as pool:
        for fut in [pool.submit(fn, i) for i in items]:
            try:
                fut.result()
            except (SnapshotError, OSError, RuntimeError) as e:
                errors.append(str(e))
    return errors


# -- create --------------------------------------------------------------


def snapshot_bytes(vms: list[VMInfo]) -> int:
    """The most a snapshot of *vms* writes: each guest's RAM and the
    blocks its data disks hold."""
    need = sum(_ram_bytes(vm) for vm in vms)
    return need + disk_floor.allocated(p for _o, p in data_disks(vms))


def _ram_bytes(vm: VMInfo) -> int:
    bar = p2pmem.parse(vm.p2pmem).size_mb if vm.p2pmem else 0
    return (vm.mem + bar) * disk_floor.MIB


def _space_problem(
    reservation: str, need: int, floor: int, scope: Path, label: str
) -> str | None:
    """Reserve space for a snapshot or a staged copy of its RAM."""
    where = scope.parent
    r = disk_reserve.admit(
        floor,
        disk_reserve.Machine(
            reservation,
            (reservation,),
            where,
            0,
            where,
            0,
            scope,
            need,
        ),
    )
    if r is None or r.ok:
        return None
    return (
        f"not enough space for {label} in {where}: it needs up to "
        f"{disk_floor.fmt(need)}; {r.reason} (--disk-floor)"
    )


def _qemu_platform(vm: VMInfo) -> str:
    if vm.backend == whpx.BACKEND and whpx.uses_tcg(vm.arch):
        return f"{whpx.BACKEND}-{vm.arch}"
    return vm.backend or vm.arch


def qemu_build(platform: str) -> str:
    """The version line of the QEMU selected for an architecture or WHPX."""
    binary = (
        whpx.qemu_binary(platform.removeprefix(f"{whpx.BACKEND}-"))
        if platform == whpx.BACKEND or platform.startswith(f"{whpx.BACKEND}-")
        else qemu_binary_for_arch(platform or "x86_64")
    )
    try:
        r = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"unknown ({e})"
    if r.returncode != 0:
        return f"unknown (exit status {r.returncode})"
    lines = (r.stdout or "").splitlines()
    return lines[0].strip() if lines else "unknown"


def _qemu_builds(vms: list[VMInfo]) -> dict[str, str]:
    return {
        platform: qemu_build(platform)
        for platform in sorted({_qemu_platform(vm) for vm in vms})
    }


_VERSION_RE = re.compile(r"version (\d+)\.(\d+)\.(\d+)")


def _version_problems(
    vms: list[VMInfo],
    effective: dict[str, dict[str, Any]],
    builds: dict[str, str] | None = None,
) -> list[str]:
    """A node whose QEMU is older than the installed one cannot be
    restored by the installed one: refuse it now rather than then."""
    from . import host_dump
    from .page_reporting import DEVICE_ID

    out = []
    if builds is None:
        builds = _qemu_builds(vms)
    for vm in vms:
        if host_dump.booted_with(vm) == effective[vm.name]["kdump"]:
            out.append(
                f"{vm.name}: crash policy changed since QEMU started; stop and start it first"
            )
        version = builds[_qemu_platform(vm)]
        match = _VERSION_RE.search(version)
        if not match:
            if vm.backend == whpx.BACKEND:
                out.append(
                    f"{vm.name}: cannot verify the selected Windows QEMU: {version}"
                )
            continue
        try:
            info = qmp.default_qmp(vm, "query-version")
            v = info["qemu"]
            if vm.backend == whpx.BACKEND:
                if not whpx.uses_tcg(vm.arch) and not qmp.default_qmp(
                    vm,
                    "qom-get",
                    {"path": "/machine", "property": "whpx-snapshot"},
                ):
                    if (
                        "snapshot-pmu" in whpx.qemu_features()
                        and qmp.default_qmp(
                            vm,
                            "qom-get",
                            {"path": "/machine", "property": "whpx-guest-pmu"},
                        )
                    ):
                        out.append(
                            f"{vm.name}: WHPX cannot save the guest performance monitor; "
                            "restart with snapshot=on in accel_options"
                        )
                    else:
                        out.append(
                            f"{vm.name}: WHPX snapshot mode is unavailable"
                        )
                expected = effective[vm.name]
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
                balloon = any(device["name"] == DEVICE_ID for device in devices)
                if balloon != expected["page_reporting"]:
                    out.append(
                        f"{vm.name}: page_reporting changed since QEMU started; "
                        "stop and start it first"
                    )
        except (RuntimeError, OSError, KeyError, TypeError) as e:
            out.append(f"{vm.name}: cannot verify its running QEMU: {e}")
            continue
        running = (v.get("major"), v.get("minor"), v.get("micro"))
        if running != tuple(int(x) for x in match.groups()):
            out.append(
                f"{vm.name}: runs QEMU {'.'.join(map(str, running))}, but "
                f"{match.group(0)} is installed; stop and start it first"
            )
        elif vm.backend == whpx.BACKEND:
            package = (
                version[match.end() :]
                .strip()
                .removeprefix("(")
                .removesuffix(")")
            )
            if info.get("package", "") != package:
                out.append(
                    f"{vm.name}: Windows QEMU build changed; "
                    "stop and start it first"
                )
    return out


@contextlib.contextmanager
def _locked(vms: list[VMInfo], doing: str = "snapshot") -> Any:
    """Hold every node's deploy lock, so no deploy writes into a node
    while it is saved or put back."""
    from .vm_claim import DeployInProgress, deploy_lock

    with contextlib.ExitStack() as stack:
        for vm in sorted(vms, key=lambda v: v.name):
            try:
                stack.enter_context(deploy_lock(vm.name, doing=doing))
            except DeployInProgress as e:
                raise SnapshotError(f"{vm.name}: {e}") from e
        yield


def _fsync_tree(path: Path) -> None:
    """Flush the snapshot's files and directory before it is published."""
    for p in path.iterdir():
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    _fsync_dir(path)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(path: Path) -> None:
    # Group writable: a root QEMU, or another ltvm user's, writes the
    # RAM files here.
    for p in reversed([path, *path.parents]):
        if p.exists():
            continue
        p.mkdir(mode=0o2775)
        try:
            os.chmod(p, 0o2775)
        except OSError:
            pass


def create(
    kind: str,
    name: str,
    vms: list[VMInfo],
    tag: str,
    *,
    cluster: ClusterInfo | None = None,
    floor: int,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Save *vms* as snapshot *tag* of scope (*kind*, *name*); return
    the manifest.  The nodes are running again when it returns, or
    raises."""
    check_tag(tag)
    if snapshot_dir(kind, name, tag).exists():
        raise SnapshotError(
            f"snapshot {tag!r} of {name} exists; delete it first "
            f"(--delete {tag})"
        )
    problems = refusals(vms, single=kind == VM)
    if problems:
        raise SnapshotError(
            "cannot snapshot:\n" + "\n".join(f"  {p}" for p in problems)
        )
    backend = (
        whpx.BACKEND if any(vm.backend == whpx.BACKEND for vm in vms) else ""
    )
    scope = scope_dir(kind, name, backend=backend)
    final = scope / tag
    space = _space_problem(
        f"snapshot:{kind}-{name}",
        snapshot_bytes(vms),
        floor,
        scope,
        "the snapshot",
    )
    if space:
        raise SnapshotError(space)
    with _locked(vms):
        if snapshot_dir(kind, name, tag).exists():
            raise SnapshotError(f"snapshot {tag!r} of {name} already exists")
        effective = {vm.name: effective_of(vm) for vm in vms}
        builds = _qemu_builds(vms)
        build_id = whpx.qemu_build_id() if backend else ""
        versions = _version_problems(vms, effective, builds)
        windows_builds = {
            builds[_qemu_platform(vm)]
            for vm in vms
            if vm.backend == whpx.BACKEND
        }
        if windows_builds and (
            not build_id
            or any(
                not build.endswith(f" {build_id})") for build in windows_builds
            )
        ):
            versions.append(
                "the Windows QEMU bundle must carry a matching build-id in LTVM-QEMU and --version"
            )
        if versions:
            raise SnapshotError("cannot snapshot:\n" + "\n".join(versions))
        return _create(
            kind,
            name,
            vms,
            tag,
            final,
            cluster,
            log,
            effective,
            floor,
            builds,
            build_id,
        )


@contextlib.contextmanager
def _ram_paths(
    vms: list[VMInfo], paths: dict[str, Path], *, saving: bool, floor: int
) -> Iterator[dict[str, Path]]:
    """Stage a WHPX stream when the snapshot directory is on WSL storage."""
    with contextlib.ExitStack() as stack:
        staged = paths.copy()
        directory = None
        reservation = ""
        need = 0
        for vm in vms:
            path = paths[vm.name]
            if vm.backend != whpx.BACKEND:
                continue
            try:
                whpx.win_path(path.resolve())
                continue
            except whpx.WhpxError:
                pass
            if directory is None:
                reservation = f"snapshot-ram:{secrets.token_hex(8)}"
                stack.callback(disk_reserve.forget, reservation)
                directory = Path(
                    stack.enter_context(
                        tempfile.TemporaryDirectory(
                            prefix=".snapshot-", dir=whpx.store()
                        )
                    )
                )
            staged[vm.name] = directory / path.name
            need += _ram_bytes(vm) if saving else path.stat().st_size
        if directory is not None:
            problem = _space_problem(
                reservation, need, floor, directory, "WHPX RAM staging"
            )
            if problem:
                raise SnapshotError(problem)
        transfers = [
            (path, paths[name]) if saving else (paths[name], path)
            for name, path in staged.items()
            if path != paths[name]
        ]
        if saving:
            yield staged
        errors = _parallel(transfers, lambda pair: shutil.copyfile(*pair))
        if errors:
            raise SnapshotError("cannot stage WHPX RAM: " + "; ".join(errors))
        if not saving:
            yield staged


def _create(
    kind: str,
    name: str,
    vms: list[VMInfo],
    tag: str,
    final: Path,
    cluster: ClusterInfo | None,
    log: Callable[[str], None],
    effective: dict[str, dict[str, Any]],
    floor: int,
    builds: dict[str, str],
    build_id: str,
) -> dict[str, Any]:
    # Unique per snapshot: a VM's and its cluster's snapshots may share
    # a tag, and the qcow2 holds both.
    root_id = f"{tag}.{secrets.token_hex(3)}"
    work = final.with_name(f".{final.name}{PARTIAL}")
    try:
        mapped = all(qmp.mapped_ram_supported(vm) for vm in vms)
    except (RuntimeError, OSError) as e:
        raise SnapshotError(f"cannot ask QEMU about its migration: {e}")
    if work.exists():
        shutil.rmtree(work)
    _mkdir(work)
    disks = data_disks(vms)
    ram = {vm.name: work / f"{vm.name}.ram" for vm in vms}
    copies = {path: work / path.name for _o, path in disks}
    by_name = {vm.name: vm for vm in vms}
    sparse = {path: not by_name[owner].disk_prealloc for owner, path in disks}
    rooted: list[VMInfo] = []
    timings: dict[str, float] = {}

    t0 = time.monotonic()
    needs_resume = False
    stuck: qmp.SnapshotQmpError | None = None
    try:
        with _ram_paths(vms, ram, saving=True, floor=floor) as paths:
            needs_resume = True
            try:
                qmp.pause_all(vms)
            except qmp.SnapshotQmpError as e:
                needs_resume = False
                raise SnapshotError(f"could not pause every node:\n{e}") from e
            paused = time.monotonic()

            errors = _parallel(
                vms, lambda vm: _root_create(vm, root_id, rooted)
            )
            if errors:
                raise SnapshotError("; ".join(errors))
            t_disk = time.monotonic()
            errors = _parallel(
                disks,
                lambda d: _copy(d[1], copies[d[1]], sparse=sparse[d[1]]),
            )
            if errors:
                raise SnapshotError("; ".join(errors))
            timings["disks_s"] = round(time.monotonic() - t_disk, 2)
            t_ram = time.monotonic()
            sizes = qmp.save_all(
                vms, paths, mapped_ram=mapped, timeout=SAVE_TIMEOUT
            )
            timings["ram_s"] = round(time.monotonic() - t_ram, 2)
            timings["paused_s"] = round(time.monotonic() - paused, 2)

            # Publish a complete snapshot even if a node will not resume.
            try:
                qmp.resume_all(vms)
            except qmp.SnapshotQmpError as e:
                stuck = e
            else:
                needs_resume = False
            t_copy = time.monotonic()
        if paths != ram:
            timings["ram_copy_s"] = round(time.monotonic() - t_copy, 2)
    except BaseException as e:
        if needs_resume:
            _resume_after_failure(vms)
        for vm in rooted:
            with contextlib.suppress(RuntimeError, OSError):
                qmp.root_snapshot_delete(vm, root_id)
        shutil.rmtree(work, ignore_errors=True)
        if isinstance(e, (SnapshotError, RuntimeError, OSError)):
            raise SnapshotError(f"snapshot failed: {e}") from e
        raise
    timings["total_s"] = round(time.monotonic() - t0, 2)

    manifest: dict[str, Any] = {
        "format": FORMAT,
        "kind": kind,
        "name": name,
        "tag": tag,
        "created": int(time.time()),
        "mapped_ram": mapped,
        "qemu": builds,
        **({"whpx_build_id": build_id} if build_id else {}),
        "root_id": root_id,
        "root_snapshot": qmp.root_snapshot_name(root_id),
        "nodes": {
            vm.name: {
                "ram": ram[vm.name].name,
                "ram_bytes": sizes.get(vm.name, 0),
                "config": config_of(vm),
                "effective": effective[vm.name],
                "deploy": {k: getattr(vm, k) for k in _DEPLOY},
            }
            for vm in vms
        },
        "disks": [
            {
                "owner": owner,
                "path": str(path),
                "copy": copies[path].name,
                "bytes": copies[path].stat().st_size,
            }
            for owner, path in disks
        ],
        "timings": timings,
    }
    if cluster is not None:
        manifest["cluster"] = {
            "nodes": [n.name for n in cluster.get_nodes()],
            **{k: getattr(cluster, k) for k in _CLUSTER_DEPLOY},
        }
    t_sync = time.monotonic()
    try:
        (work / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        _fsync_tree(work)
        os.replace(work, final)
        _fsync_dir(final.parent)
    except OSError as e:
        for vm in rooted:
            with contextlib.suppress(RuntimeError, OSError):
                qmp.root_snapshot_delete(vm, root_id)
        shutil.rmtree(work, ignore_errors=True)
        raise SnapshotError(f"snapshot failed writing {work}: {e}") from e
    timings["sync_s"] = round(time.monotonic() - t_sync, 2)
    if stuck is not None:
        raise SnapshotError(
            f"snapshot {tag!r} is saved, but these nodes stay paused, "
            f"QMP cont failed:\n{stuck}"
        )
    manifest["bytes"] = du(final)
    log(
        f"snapshot '{tag}' of {name}: {len(vms)} node(s), "
        f"{disk_floor.fmt(manifest['bytes'])}, guests paused "
        f"{timings['paused_s']}s"
    )
    return manifest


def _root_create(vm: VMInfo, tag: str, done: list[VMInfo]) -> None:
    qmp.root_snapshot_create(vm, tag)
    done.append(vm)


def _resume_after_failure(vms: list[VMInfo]) -> None:
    try:
        qmp.resume_all(vms)
    except qmp.SnapshotQmpError as e:
        print(f"warning: could not resume: {e}", file=sys.stderr)


# -- restore -------------------------------------------------------------


def load_manifest(kind: str, name: str, tag: str) -> dict[str, Any]:
    check_tag(tag)
    path = snapshot_dir(kind, name, tag) / MANIFEST
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise SnapshotError(
            f"no snapshot {tag!r} of {name} (list them: --list)"
        ) from None
    except (OSError, ValueError) as e:
        raise SnapshotError(f"unreadable snapshot manifest {path}: {e}")
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise SnapshotError(
            f"snapshot {tag!r} of {name} has format "
            f"{data.get('format') if isinstance(data, dict) else '?'}; "
            f"this ltvm reads {FORMAT}"
        )
    if (data.get("kind"), data.get("name"), data.get("tag")) != (
        kind,
        name,
        tag,
    ):
        raise SnapshotError(
            f"{path} is the manifest of {data.get('kind')} "
            f"{data.get('name')} {data.get('tag')!r}, not of this snapshot"
        )
    files = [n.get("ram", "") for n in data.get("nodes", {}).values()]
    files += [d.get("copy", "") for d in data.get("disks", [])]
    if any(not f or Path(f).name != f or f.startswith(".") for f in files):
        raise SnapshotError(f"{path} names a file outside its directory")
    return data


def restore_problems(
    manifest: dict[str, Any],
    vms: list[VMInfo],
    *,
    cluster: ClusterInfo | None = None,
    tags: Callable[[VMInfo], set[str]] | None = None,
) -> list[str]:
    """Every reason *manifest* cannot be restored onto *vms*."""
    from .image_store import check_backing
    from .kernel_store import check_kernel

    tags = tags or overlay_tags
    out = []
    where = snapshot_dir(manifest["kind"], manifest["name"], manifest["tag"])
    expected = {str(p) for _o, p in data_disks(vms)}
    saved_disks = {d["path"] for d in manifest["disks"]}
    if saved_disks != expected:
        out.append(
            f"the nodes' data disks are now {', '.join(sorted(expected))}; "
            f"the snapshot has {', '.join(sorted(saved_disks))}"
        )
    saved = manifest["nodes"]
    names = [vm.name for vm in vms]
    if sorted(saved) != sorted(names):
        out.append(
            f"the snapshot has nodes {', '.join(sorted(saved))}; now "
            f"there are {', '.join(sorted(names))}"
        )
    if cluster is not None and "cluster" in manifest:
        now = [n.name for n in cluster.get_nodes()]
        if manifest["cluster"].get("nodes") != now:
            out.append("the cluster's node list changed since the snapshot")
    for vm in vms:
        node = saved.get(vm.name)
        if node is None:
            continue
        for change in config_changes(node["config"], vm):
            out.append(f"{vm.name}: {change}")
        effective = effective_of(vm)
        for key, was in (node.get("effective") or {}).items():
            here = effective.get(key)
            matches = here == was
            if (
                key == "machine"
                and vm.backend == whpx.BACKEND
                and isinstance(was, str)
                and isinstance(here, str)
            ):
                matches = _whpx_machine_signature(
                    here
                ) == _whpx_machine_signature(was)
            if not matches:
                out.append(
                    f"{vm.name}: {key} is {here!r} on this host now, "
                    f"{was!r} at the snapshot"
                )
        why = check_backing(vm) or check_kernel(vm)
        if why:
            out.append(f"{vm.name}: {why}")
        ram = where / node["ram"]
        if not ram.is_file():
            out.append(f"{vm.name}: RAM file {node['ram']} is missing")
        elif node.get("ram_bytes") and ram.stat().st_size != node["ram_bytes"]:
            out.append(
                f"{vm.name}: RAM file {node['ram']} is "
                f"{ram.stat().st_size} bytes, the snapshot wrote "
                f"{node['ram_bytes']}"
            )
        if not vm.overlay_path.exists():
            out.append(f"{vm.name}: overlay {vm.overlay_path} is missing")
        elif manifest["root_snapshot"] not in tags(vm):
            out.append(
                f"{vm.name}: its overlay has no snapshot "
                f"{manifest['root_snapshot']!r}"
            )
    for disk in manifest["disks"]:
        copy = where / disk["copy"]
        if not copy.is_file():
            out.append(f"disk copy {disk['copy']} is missing")
        elif "bytes" in disk and copy.stat().st_size != disk["bytes"]:
            out.append(
                f"disk copy {disk['copy']} is {copy.stat().st_size} bytes, "
                f"the snapshot wrote {disk['bytes']}"
            )
    if saved_id := manifest.get("whpx_build_id"):
        selected_id = whpx.qemu_build_id()
        if saved_id != selected_id:
            out.append(
                "Windows QEMU build-id changed since the snapshot: "
                f"{saved_id} -> {selected_id or 'missing'}"
            )
    for arch, built in (manifest.get("qemu") or {}).items():
        running = qemu_build(arch)
        if running != built:
            out.append(
                f"QEMU changed since the snapshot: {built!r} -> {running!r}"
            )
    out += [f"{vm.name}: {why}" for vm in vms for why in unsupported(vm)]
    return out


def _prepare_whpx_restore(vms: list[VMInfo]) -> dict[str, WhpxLaunch]:
    from . import host_dump, whpx_qmp
    from .qemu_run import _prepare_log, is_running, prepare_whpx_launch

    plans = {}
    ports: set[int] = set()
    accelerators = set()
    for vm in vms:
        if vm.backend != whpx.BACKEND:
            continue
        try:
            plan = prepare_whpx_launch(vm, incoming=True)
            _prepare_log(vm)
            active = is_running(vm)
            monitors = [False] if host_dump.kdump_wanted(vm) else [False, True]
            for watch in monitors:
                addr = whpx.monitor_address(vm, watch=watch)
                if addr.port in ports:
                    raise whpx.WhpxError(
                        f"restore requests QMP port {addr.port} twice"
                    )
                ports.add(addr.port)
                if not whpx._listening(addr.port, timeout=0.1):
                    continue
                if not active or (watch and not host_dump.booted_with(vm)):
                    raise whpx.WhpxError(f"QMP port {addr.port} is occupied")
                # The live watcher holds its connection, so query only the main monitor.
                if not watch:
                    with contextlib.closing(
                        host_dump.Qmp(addr, timeout=2)
                    ) as conn:
                        if (
                            conn.execute("query-name", timeout=2).get("name")
                            != vm.name
                        ):
                            raise whpx.WhpxError(
                                f"QMP port {addr.port} belongs to another guest"
                            )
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
    if plans:
        try:
            with whpx.network_launch():
                whpx.ensure_network()
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            raise SnapshotError(
                f"WHPX network unavailable before restore: {exc}"
            ) from exc
    return plans


def restore(
    manifest: dict[str, Any],
    vms: list[VMInfo],
    *,
    cluster: ClusterInfo | None = None,
    wait_seconds: int = 0,
    log: Callable[[str], None] = print,
) -> dict[str, float]:
    """Bring *vms* back to *manifest*'s state and resume them; return
    the timings."""
    with _locked(vms, "restore"):
        if any(vm.backend == whpx.BACKEND for vm in vms):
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
        problems = restore_problems(manifest, vms, cluster=cluster)
        if problems:
            raise SnapshotError(
                "cannot restore:\n" + "\n".join(f"  {p}" for p in problems)
            )
        plans = _prepare_whpx_restore(vms)
        where = snapshot_dir(
            manifest["kind"], manifest["name"], manifest["tag"]
        )
        paths = {
            vm.name: where / manifest["nodes"][vm.name]["ram"] for vm in vms
        }
        t0 = time.monotonic()
        try:
            with _ram_paths(
                vms, paths, saving=False, floor=disk_floor.floor_of({})
            ) as ram:
                copied = time.monotonic() - t0
                timings = _restore(manifest, vms, wait_seconds, ram, plans)
        except OSError as e:
            raise SnapshotError(f"restore failed: {e}") from e
        if ram != paths:
            timings["ram_copy_s"] = round(copied, 2)
            timings["total_s"] = round(time.monotonic() - t0, 2)
        _record_deploy(manifest, vms, cluster)
    log(
        f"restored {manifest['name']} to '{manifest['tag']}' in "
        f"{timings['total_s']}s"
    )
    return timings


def _check_restore_ram(vms: list[VMInfo], plans: dict[str, WhpxLaunch]) -> None:
    """Check all backing on each volume after the old QEMUs have stopped."""
    requests = {}
    volumes: dict[int | Path, tuple[Path, int]] = {}
    for vm in vms:
        plan = plans.get(vm.name)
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
                raise SnapshotError(f"cannot restore WHPX RAM: {problem[0]}")
        room = disk_reserve.ram_room(directory, requests)
        if room is not None and not room.ok:
            raise SnapshotError(f"cannot restore WHPX RAM: {room.reason}")


def _restore(
    manifest: dict[str, Any],
    vms: list[VMInfo],
    wait_seconds: int,
    ram: dict[str, Path],
    plans: dict[str, WhpxLaunch],
) -> dict[str, float]:
    from .qemu_run import is_running, kill_qemu, launch_qemu

    where = snapshot_dir(manifest["kind"], manifest["name"], manifest["tag"])
    by_name = {vm.name: vm for vm in vms}
    timings: dict[str, float] = {}
    t0 = time.monotonic()

    for vm in vms:
        kill_qemu(vm)
    timings["kill_s"] = round(time.monotonic() - t0, 2)

    _check_restore_ram(vms, plans)

    t = time.monotonic()
    name = manifest["root_snapshot"]

    def apply_root(vm: VMInfo) -> None:
        r = _qemu_img(["snapshot", "-a", name, str(vm.overlay_path)])
        if r.returncode != 0:
            raise SnapshotError(
                f"{vm.name}: qemu-img snapshot -a failed: "
                f"{(r.stderr or '').strip()}"
            )

    def put_disk(disk: dict[str, Any]) -> None:
        owner = by_name[disk["owner"]]
        _put_back(
            where / disk["copy"],
            Path(disk["path"]),
            sparse=not owner.disk_prealloc,
        )

    errors = _parallel(vms, apply_root) + _parallel(manifest["disks"], put_disk)
    if errors:
        raise SnapshotError(
            "restore failed after starting disk rollback. The nodes are stopped. "
            + "; ".join(errors)
        )
    timings["disks_s"] = round(time.monotonic() - t, 2)

    t = time.monotonic()
    try:
        for vm in vms:
            if vm.name in plans:
                launch_qemu(
                    vm,
                    wait_seconds=wait_seconds,
                    incoming=True,
                    whpx_launch=plans[vm.name],
                )
            else:
                launch_qemu(vm, wait_seconds=wait_seconds, incoming=True)
        timings["launch_s"] = round(time.monotonic() - t, 2)
        t = time.monotonic()
        qmp.load_all(
            vms,
            ram,
            mapped_ram=bool(manifest.get("mapped_ram")),
            timeout=LOAD_TIMEOUT,
            alive=is_running,
        )
        timings["ram_s"] = round(time.monotonic() - t, 2)
        qmp.resume_all(vms)
    except BaseException as e:
        # Interrupted too: a node half loaded is stopped, not left paused.
        alive = []
        for vm in vms:
            try:
                kill_qemu(vm)
            except SystemExit:
                pass
            if is_running(vm):
                alive.append(vm.name)
        state = (
            f"these nodes could not be stopped: {', '.join(alive)}"
            if alive
            else "the nodes are stopped; restore again"
        )
        if isinstance(e, SystemExit):
            # launch_qemu has printed why (host memory, most often).
            raise SnapshotError(
                f"restore failed after applying snapshot disks, {state} "
                f"(a node's QEMU did not start; "
                f"--wait SECONDS waits for host memory)"
            ) from e
        if isinstance(e, (SnapshotError, RuntimeError, OSError)):
            raise SnapshotError(
                f"restore failed after applying snapshot disks, {state}: {e}"
            ) from e
        print(
            f"error: restore interrupted after applying snapshot disks, {state}",
            file=sys.stderr,
        )
        raise
    timings["total_s"] = round(time.monotonic() - t0, 2)
    return timings


def _record_deploy(
    manifest: dict[str, Any], vms: list[VMInfo], cluster: ClusterInfo | None
) -> None:
    """The disks now hold the snapshot's deploy: say so in the records."""
    for vm in vms:
        deploy = manifest["nodes"][vm.name].get("deploy", {})
        try:
            vm.update_deploy(
                int(deploy.get("last_deploy", 0) or 0),
                str(deploy.get("build_path", "") or ""),
                str(deploy.get("kver", "") or ""),
            )
        except (PermissionError, VMNotFound) as e:
            print(
                f"warning: {vm.name}: could not record the deploy: {e}",
                file=sys.stderr,
            )
    if cluster is not None and "cluster" in manifest:
        for key in _CLUSTER_DEPLOY:
            if key in manifest["cluster"]:
                setattr(cluster, key, manifest["cluster"][key])
        try:
            cluster.save()
        except OSError as e:
            print(
                f"warning: could not record the cluster's deploy: {e}",
                file=sys.stderr,
            )


# -- list and delete -----------------------------------------------------


def list_snapshots(kind: str, name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    dirs = [
        d
        for base in _scope_dirs(kind, name)
        if base.is_dir()
        for d in base.iterdir()
    ]
    for d in sorted(dirs, key=lambda d: d.name):
        if not d.is_dir() or d.name.startswith("."):
            continue
        try:
            m = json.loads((d / MANIFEST).read_text())
        except (OSError, ValueError):
            out.append({"tag": d.name, "error": "no readable manifest"})
            continue
        out.append(
            {
                "tag": d.name,
                "created": m.get("created", 0),
                "bytes": du(d),
                "nodes": sorted(m.get("nodes", {})),
                "paused_s": m.get("timings", {}).get("paused_s"),
            }
        )
    return out


def format_list(name: str, snaps: list[dict[str, Any]]) -> str:
    if not snaps:
        return f"no memory snapshots of {name}"
    now = time.time()
    lines = [f"memory snapshots of {name}:"]
    for s in snaps:
        if "error" in s:
            lines.append(f"  {s['tag']:<24} ({s['error']})")
            continue
        age = _age(now - s["created"])
        lines.append(
            f"  {s['tag']:<24} {age:>8} ago  "
            f"{disk_floor.fmt(s['bytes']):>9}  {', '.join(s['nodes'])}"
        )
    return "\n".join(lines)


def _age(seconds: float) -> str:
    s = int(max(seconds, 0))
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def delete(kind: str, name: str, tag: str) -> None:
    """Remove snapshot *tag* and its nodes' internal root snapshots.

    The nodes are the snapshot's own, from its manifest: one destroyed
    since has nothing left to clean.  When a root snapshot cannot be
    deleted, the snapshot stays, so a retry still knows its name.
    """
    from .qemu_run import is_running

    check_tag(tag)
    d = snapshot_dir(kind, name, tag)
    if not d.is_dir():
        raise SnapshotError(f"no snapshot {tag!r} of {name}")
    try:
        m = json.loads((d / MANIFEST).read_text())
        root_id = m.get("root_id", tag)
        names = list(m.get("nodes", {}))
    except (OSError, ValueError):
        root_id, names = tag, []
    vms = []
    for n in names:
        try:
            vms.append(VMInfo.load(n))
        except (VMNotFound, ValueError):
            continue
    snap = qmp.root_snapshot_name(root_id)
    failed = []
    with _locked(vms):
        for vm in vms:
            try:
                if is_running(vm):
                    qmp.root_snapshot_delete(vm, root_id)
                elif vm.overlay_path.exists() and snap in overlay_tags(vm):
                    r = _qemu_img(
                        ["snapshot", "-d", snap, str(vm.overlay_path)]
                    )
                    if r.returncode != 0:
                        raise RuntimeError((r.stderr or "").strip())
            except (RuntimeError, OSError) as e:
                failed.append(f"{vm.name}: {e}")
        if failed:
            raise SnapshotError(
                f"kept snapshot {tag!r}: could not delete the root disk "
                f"snapshot {snap!r} of\n" + "\n".join(f"  {f}" for f in failed)
            )
        shutil.rmtree(d)


def remove_scope(kind: str, name: str) -> None:
    """Delete every snapshot of a scope whose VMs are going away."""
    for d in _scope_dirs(kind, name):
        if not d.is_dir():
            continue
        try:
            shutil.rmtree(d)
        except OSError as e:
            print(
                f"warning: could not remove the memory snapshots in {d}: {e}",
                file=sys.stderr,
            )
