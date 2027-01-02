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
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    disk_floor,
    disk_reserve,
    p2pmem,
    processes,
    whpx,
    whpx_state,
)
from . import mem_snapshot_qmp as qmp
from .processes import is_macos
from .vm_state import (
    OVERLAYS,
    QEMU_IMG,
    SETTINGS,
    ClusterInfo,
    VMInfo,
    VMNotFound,
    qemu_binary_for_arch,
)

if TYPE_CHECKING:
    from . import whpx_snapshot

FORMAT = 1
MANIFEST = "manifest.json"
PARTIAL = ".partial"  # staging is ".<tag>.partial", which no tag can name
CLUSTER = "cluster"
VM = "vm"

# A RAM file is a few GB; 10 minutes covers a slow disk on a busy host.
SAVE_TIMEOUT = 600.0
LOAD_TIMEOUT = 600.0

_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# Written back on restore: the disks now hold that deploy.
_DEPLOY = ("last_deploy", "build_path", "kver", "setup_source", "lustre")

# .info fields that change on every start or deploy, or only describe
# who made the VM or where on the host its QEMU runs; everything else
# shapes QEMU or the guest and must match for a restore.
_VOLATILE = frozenset(
    {
        "pid",
        "backend_state",
        *whpx_state.LAUNCH_FIELDS,
        "last_boot",
        *_DEPLOY,
        "pin_cpus",
        "l3_bind",
        "l3_cpus",
        "shm_sockets",
        "shm_daemon",
        "owner_id",
        "creator",
    }
)


class SnapshotError(RuntimeError):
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


def _new_scope(kind: str, name: str, vms: list[VMInfo]) -> Path:
    """Where a new snapshot of *vms* goes."""
    backend = next((vm.backend for vm in vms if vm.backend), "")
    return scope_dir(kind, name, backend=backend)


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
        # Whether commands use timewarp stays as it is, whatever is restored.
        if f.name in _VOLATILE or f.name == "timewarp":
            continue
        value = getattr(vm, f.name)
        if f.name == "nics":
            value = [str(n) for n in value]
        out[f.name] = value
    out["backend_store"] = vm.backend_state.store
    return out


def effective_of(vm: VMInfo) -> dict[str, Any]:
    """What the host's settings, not the .info, put on the QEMU command
    line in ways a migration stream depends on."""
    from . import host_dump, page_reporting
    from .qemu_run import bound_node, machine_for

    out = {
        "machine": machine_for(vm),
        "page_reporting": page_reporting.wanted(vm),
        "kdump": host_dump.kdump_wanted(vm),
    }
    if vm.backend:
        from . import whpx_snapshot

        out.update(whpx_snapshot.effective(vm))
    elif vm.host_node >= 0:
        # QEMU names the RAM differently when it binds it to a node.
        out["bound_node"] = bound_node(vm, qemu_binary_for_arch(vm.arch))
    if vm.shmrdma or any(n.type == "shmrdma" for n in vm.nics):
        from .shmrdma import STATE_FORMAT

        out["shmrdmad_state"] = STATE_FORMAT
    return out


def _runs_bound(vm: VMInfo) -> bool:
    """Whether *vm*'s own QEMU binds its RAM to a host node."""
    return any(b",host-nodes=" in arg for arg in processes.argv(vm.pid))


def _runs_recorded_machine(vm: VMInfo) -> bool:
    """Whether *vm*'s QEMU was started with its recorded machine type.
    An ltvm from before the record ignores it."""
    from .qemu_run import machine_for

    try:
        argv = processes.argv(vm.pid)
        value = argv[argv.index(b"-machine") + 1].decode()
    except (ValueError, IndexError):
        return False
    want = machine_for(vm)
    return value == want or value.startswith(want + ",")


def config_changes(saved: dict[str, Any], vm: VMInfo) -> list[str]:
    """What differs between the snapshot's record of a node and *vm* now."""
    now = config_of(vm)
    changes = []
    for key in sorted((set(saved) | set(now)) - _VOLATILE):
        if key == "backend_store" and not saved.get(key):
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
    if vm.backend:
        from . import whpx_snapshot

        return whpx_snapshot.unsupported(vm)
    why = []
    if vm.nesting and is_macos():
        why.append(
            "--nesting on macOS (such a guest often hangs after its state "
            "is loaded)"
        )
    if vm.p2pmem:
        why.append("--p2pmem (ivshmem on shared memory)")
    passthrough = [str(n) for n in vm.nics if n.type == "passthrough"]
    if passthrough:
        why.append(f"passthrough NICs {', '.join(passthrough)} (vfio)")
    if vm.ost_pi:
        why.append(
            "--ost-pi (QEMU saves an NVMe disk only without a namespace "
            "device of its own)"
        )
    if vm.nvme_sizes and _version(qemu_build(vm.arch)) < NVME_SAVE_QEMU:
        why.append("local NVMe disks (QEMU before 11.1 cannot save them)")
    return why


def host_problems() -> list[str]:
    """Why this host cannot take or restore memory snapshots.

    The QEMUs, the snapshot files and the disks they replace must all
    belong to the user: a root QEMU writes its RAM file 0600 as root,
    and on a classic host the overlays directory is root's.
    """
    from . import rootless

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


def _shmrdmad_problems(vm: VMInfo) -> list[str]:
    """Why running *vm*'s devices on shmrdmad cannot be saved now."""
    from . import shmlink

    out = []
    try:
        blocked = qmp.migration_blockers(vm)
    except (RuntimeError, OSError) as e:
        return [f"{vm.name}: cannot ask QEMU whether it can be saved: {e}"]
    if blocked:
        out.append(
            f"{vm.name}: the shmrdmad it runs on cannot save its devices "
            f"({'; '.join(blocked)}); an older ltvm started it. Stop the "
            f"VMs that use it, run `ltvm vm shmrdmad stop`, and start "
            f"them again"
        )
    try:
        faults = sorted(shmlink.rules(vm))
    except shmlink.LinkError:
        faults = []
    if faults:
        # The rule stays with the daemon while the guest is rewound.
        out.append(
            f"{vm.name}: {', '.join(faults)} has a link fault, which a "
            f"snapshot does not hold; clear it first (`ltvm vm link "
            f"{vm.name} {faults[0]} up`)"
        )
    return out


def refusals(vms: list[VMInfo], *, single: bool) -> list[str]:
    """Every reason the snapshot of *vms* is refused, one line each."""
    from .admission import _cluster_nodes
    from .qemu_run import is_running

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
            elif vm.shared_ram and not vm.backend:
                out += _shmrdmad_problems(vm)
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
        own = [] if vm.disks_from else vm.disk_paths()
        for path in own + vm.nvme_paths():
            if path not in seen:
                seen.add(path)
                out.append((vm.name, path))
    return out


def _copy(src: Path, dst: Path, *, sparse: bool) -> None:
    """Copy *src* to *dst*, keeping holes (or not), reflinked where the
    filesystem can."""
    if sparse and whpx.copy_snapshot_disk(src, dst):
        return
    if is_macos():
        how = ["-c"]  # an APFS clone, holes and all; a copy elsewhere
    else:
        how = ["--reflink=auto", f"--sparse={'always' if sparse else 'never'}"]
    r = subprocess.run(
        ["cp", *how, str(src), str(dst)],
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


def _qemu_img(
    args: list[str], timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [QEMU_IMG, *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def overlay_tags(vm: VMInfo, timeout: float | None = None) -> set[str]:
    """The names of the snapshots in *vm*'s root disk, which may be open
    in a QEMU.  Not from `qemu-img snapshot -l`, whose table does not show
    where a name with a space ends."""
    r = _qemu_img(
        ["info", "-U", "--output=json", str(vm.overlay_path)], timeout
    )
    if r.returncode != 0:
        why = (r.stderr or "").strip() or f"qemu-img: rc={r.returncode}"
        raise SnapshotError(f"cannot list the snapshots of {vm.name}: {why}")
    return {s["name"] for s in json.loads(r.stdout).get("snapshots", [])}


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
            except (RuntimeError, OSError) as e:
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
    kind: str, name: str, vms: list[VMInfo], floor: int
) -> str | None:
    """Reserve the snapshot's room host wide (disk_reserve), or say why
    the snapshot directory's filesystem would keep less than *floor*.
    The reservation names the snapshot, not its nodes, so it adds to
    what their own reservations hold; it lasts while this process
    runs, which covers the write."""
    need = snapshot_bytes(vms)
    scope = _new_scope(kind, name, vms)
    where = scope.parent
    r = disk_reserve.admit(
        floor,
        disk_reserve.Machine(
            f"snapshot:{kind}-{name}",
            (f"snapshot:{kind}-{name}",),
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
        f"not enough space for the snapshot in {where}: it needs up to "
        f"{disk_floor.fmt(need)}; {r.reason} (--disk-floor)"
    )


def _qemu_platform(vm: VMInfo) -> str:
    if vm.backend:
        from . import whpx_snapshot

        return whpx_snapshot.platform(vm)
    return vm.arch


def qemu_build(platform: str) -> str:
    """The version line of the QEMU selected for an architecture or WHPX:
    a restore needs the QEMU that saved the snapshot, or a newer one when
    the VM records its machine type (_qemu_problem)."""
    if platform.startswith(whpx.BACKEND):
        from . import whpx_snapshot

        binary = whpx_snapshot.qemu_binary(platform)
    else:
        binary = qemu_binary_for_arch(platform or "x86_64")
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
# The first QEMU whose NVMe device can be saved.
NVME_SAVE_QEMU = (11, 1, 0)


def _version(build: str) -> tuple[int, ...]:
    """The version in a ``--version`` line; () when there is none."""
    m = _VERSION_RE.search(build)
    return tuple(int(x) for x in m.groups()) if m else ()


def _qemu_problem(built: str, running: str, vms: list[VMInfo]) -> str | None:
    """Why QEMU *running* cannot load what *built* saved of *vms*.

    A versioned machine type means the same devices in every later QEMU
    that still has it.
    """
    from .qemu_run import machine_types

    if running == built:
        return None
    changed = f"QEMU changed since the snapshot: {built!r} -> {running!r}"
    if any(vm.backend for vm in vms):
        # The machine type does not cover the WHPX accelerator's state.
        return changed
    plain = [vm.name for vm in vms if not vm.machine]
    if plain:
        return (
            f"{changed} ({', '.join(plain)} made before ltvm recorded the "
            f"machine type)"
        )
    was, now = _version(built), _version(running)
    if not was or not now or now < was:
        return f"{changed}; only the same QEMU or a newer one can load it"
    for vm in vms:
        if vm.machine not in machine_types(qemu_binary_for_arch(vm.arch)):
            return f"{changed}, which has no machine type {vm.machine}"
    return None


def _version_problems(
    vms: list[VMInfo],
    effective: dict[str, dict[str, Any]],
    builds: dict[str, str] | None = None,
) -> list[str]:
    """A node whose own QEMU saves what the installed one cannot load:
    refuse it now rather than at the restore."""
    from . import host_dump, qemu_run

    out = []
    if builds is None:
        builds = _qemu_builds(vms)
    for vm in vms:
        if host_dump.booted_with(vm) == effective[vm.name]["kdump"]:
            out.append(
                f"{vm.name}: crash policy changed since QEMU started; stop "
                f"and start it first"
            )
        if is_macos() and not vm.backend and not qemu_run.can_save_gic(vm):
            out.append(
                f"{vm.name}: an older ltvm started its QEMU, which would "
                f"abort while it is saved; stop and start it first"
            )
            continue
        if vm.backend:
            from . import whpx_snapshot

            out += whpx_snapshot.running_problems(
                vm, effective[vm.name], builds[_qemu_platform(vm)]
            )
            continue
        if vm.machine and not _runs_recorded_machine(vm):
            out.append(
                f"{vm.name}: its QEMU was not started with machine type "
                f"{vm.machine} (an older ltvm started it?); stop and start "
                f"it first"
            )
            continue
        if vm.host_node >= 0 and _runs_bound(vm) != (
            effective[vm.name]["bound_node"] >= 0
        ):
            out.append(
                f"{vm.name}: the installed QEMU binds its memory to host "
                f"node {vm.host_node} differently from the one it runs on; "
                f"stop and start it first"
            )
            continue
        installed = _version(builds[vm.arch])
        if not installed:
            continue
        try:
            v = qmp.default_qmp(vm, "query-version")["qemu"]
        except (RuntimeError, OSError, KeyError, TypeError) as e:
            out.append(f"{vm.name}: cannot ask its QEMU's version: {e}")
            continue
        running = (v.get("major"), v.get("minor"), v.get("micro"))
        if vm.nvme_sizes and running < NVME_SAVE_QEMU:
            out.append(
                f"{vm.name}: runs QEMU {'.'.join(map(str, running))}, which "
                f"cannot save local NVMe disks; stop and start it first"
            )
        elif running > installed or (running != installed and not vm.machine):
            out.append(
                f"{vm.name}: runs QEMU {'.'.join(map(str, running))}, but "
                f"version {'.'.join(map(str, installed))} is installed; "
                f"stop and start it first"
            )
    return out


@contextlib.contextmanager
def _locked(vms: list[VMInfo], doing: str = "snapshot") -> Any:
    """Hold every node's deploy lock, so no deploy writes into a node
    while it is saved or put back."""
    from .vm_claim import DeployInProgress, deploy_locks

    try:
        with deploy_locks([vm.name for vm in vms], doing=doing):
            yield
    except DeployInProgress as e:
        raise SnapshotError(str(e)) from e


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
    final = _new_scope(kind, name, vms) / tag
    space = _space_problem(kind, name, vms, floor)
    if space:
        raise SnapshotError(space)
    with _locked(vms):
        if snapshot_dir(kind, name, tag).exists():
            raise SnapshotError(f"snapshot {tag!r} of {name} already exists")
        effective = {vm.name: effective_of(vm) for vm in vms}
        builds = _qemu_builds(vms)
        versions = _version_problems(vms, effective, builds)
        build_id = ""
        if any(vm.backend for vm in vms):
            from . import whpx_snapshot

            build_id = whpx.qemu_build_id()
            versions += whpx_snapshot.bundle_problems(builds, build_id)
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
            builds,
            floor,
            build_id,
        )


def _create(
    kind: str,
    name: str,
    vms: list[VMInfo],
    tag: str,
    final: Path,
    cluster: ClusterInfo | None,
    log: Callable[[str], None],
    effective: dict[str, dict[str, Any]],
    builds: dict[str, str],
    floor: int,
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
    needs_resume = True
    stuck: qmp.SnapshotQmpError | None = None
    stage: whpx_snapshot.Stage | None = None
    try:
        if any(vm.backend for vm in vms):
            from . import whpx_snapshot

            needs_resume = False  # still running
            stage = whpx_snapshot.stage_save(vms, ram, floor)
            needs_resume = True
        try:
            qmp.pause_all(vms)
        except qmp.SnapshotQmpError as e:
            needs_resume = False  # pause_all has resumed them
            raise SnapshotError(f"could not pause every node:\n{e}") from e
        paused = time.monotonic()

        errors = _parallel(vms, lambda vm: _root_create(vm, root_id, rooted))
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
        paths = stage.paths if stage is not None else ram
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
        if stage is not None:
            stage.finish(timings)
    except BaseException as e:
        # Interrupted too: never leave the guests paused.
        if needs_resume:
            _resume_after_failure(vms)
        if stage is not None:
            stage.abort()
        for vm in rooted:
            with contextlib.suppress(RuntimeError, OSError):
                qmp.root_snapshot_delete(vm, root_id)
        shutil.rmtree(work, ignore_errors=True)
        if isinstance(e, (RuntimeError, OSError)):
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
            **{k: getattr(cluster, k) for k in SETTINGS},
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
            if vm.backend:
                from . import whpx_snapshot

                matches = whpx_snapshot.same_effective(key, here, was)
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
            continue
        try:
            if manifest["root_snapshot"] not in tags(vm):
                out.append(
                    f"{vm.name}: its overlay has no snapshot "
                    f"{manifest['root_snapshot']!r}"
                )
        except SnapshotError as e:
            out.append(str(e))
    for disk in manifest["disks"]:
        copy = where / disk["copy"]
        if not copy.is_file():
            out.append(f"disk copy {disk['copy']} is missing")
        elif "bytes" in disk and copy.stat().st_size != disk["bytes"]:
            out.append(
                f"disk copy {disk['copy']} is {copy.stat().st_size} bytes, "
                f"the snapshot wrote {disk['bytes']}"
            )
    if build_id := manifest.get("whpx_build_id"):
        from . import whpx_snapshot

        out += whpx_snapshot.build_id_problems(build_id)
    for platform, built in (manifest.get("qemu") or {}).items():
        why = _qemu_problem(
            built,
            qemu_build(platform),
            [vm for vm in vms if _qemu_platform(vm) == platform],
        )
        if why:
            out.append(why)
    out += [f"{vm.name}: {why}" for vm in vms for why in unsupported(vm)]
    return out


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
        windows = any(vm.backend for vm in vms)
        if windows:
            from . import whpx_snapshot

            whpx_snapshot.restore_ready()
        problems = restore_problems(manifest, vms, cluster=cluster)
        if problems:
            raise SnapshotError(
                "cannot restore:\n" + "\n".join(f"  {p}" for p in problems)
            )
        if windows:
            timings = whpx_snapshot.restore(manifest, vms, wait_seconds)
        else:
            timings = _restore(manifest, vms, wait_seconds)
        _record_deploy(manifest, vms, cluster)
    log(
        f"restored {manifest['name']} to '{manifest['tag']}' in "
        f"{timings['total_s']}s"
    )
    return timings


def _restore(
    manifest: dict[str, Any],
    vms: list[VMInfo],
    wait_seconds: int,
    staged: whpx_snapshot.Restore | None = None,
) -> dict[str, float]:
    from .admission import keep_room, room_for

    # Nothing is stopped until there is room for the nodes that are down.
    with keep_room(vms) as kept, room_for(vms, wait_seconds):
        return _restore_kept(manifest, vms, wait_seconds, staged, kept)


def _restore_kept(
    manifest: dict[str, Any],
    vms: list[VMInfo],
    wait_seconds: int,
    staged: whpx_snapshot.Restore | None,
    kept: set[str],
) -> dict[str, float]:
    from .qemu_run import is_running, kill_qemu
    from .vm_launch import launch_qemu

    where = snapshot_dir(manifest["kind"], manifest["name"], manifest["tag"])
    by_name = {vm.name: vm for vm in vms}
    timings: dict[str, float] = {}
    t0 = time.monotonic()

    for vm in vms:
        kill_qemu(vm)
    timings["kill_s"] = round(time.monotonic() - t0, 2)

    if staged is not None:
        staged.check_room(vms)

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
            launch_qemu(
                vm,
                wait_seconds=wait_seconds,
                incoming=True,
                plans=staged.plans if staged else None,
                kept=vm.name in kept,
            )
        timings["launch_s"] = round(time.monotonic() - t, 2)
        t = time.monotonic()
        qmp.load_all(
            vms,
            staged.paths
            if staged
            else {
                vm.name: where / manifest["nodes"][vm.name]["ram"] for vm in vms
            },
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
        if isinstance(e, (RuntimeError, OSError)):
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
                str(deploy.get("setup_source", "") or ""),
                deploy.get("lustre"),
            )
        except (PermissionError, VMNotFound) as e:
            print(
                f"warning: {vm.name}: could not record the deploy: {e}",
                file=sys.stderr,
            )
    if cluster is not None and "cluster" in manifest:
        # A setting that the ltvm of the snapshot did not know is at its
        # default.
        cluster.set(manifest["cluster"])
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
