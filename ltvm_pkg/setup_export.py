"""Turn local VM records into a portable recipe for fresh disks."""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import sys
from pathlib import Path

from . import (
    __version__,
    guest_reclaim,
    host_dump,
    image_store,
    kernel_store,
    l3_bind,
    local_sh,
    page_reporting,
    real_nids,
    vcpu_pin,
)
from .cli.util import release_tag_file
from .deploy import read_local_sh
from .mem_snapshot import qemu_build
from .nic_spec import DEFAULT_SPEED
from .processes import is_running
from .setup_schema import SCHEMA, Record, portable_nic, validate
from .setup_source import (
    ATTACHMENT,
    file_hash,
    save_source,
    source_files,
    tree_hash,
)
from .vm_commands import _os_family_for_vm
from .vm_net import run_ssh
from .vm_state import (
    ClusterInfo,
    ClusterNode,
    ClusterNotFound,
    VMInfo,
    one_node,
)

MIB = 1024 * 1024


def mounted(vm: VMInfo) -> bool:
    if not is_running(vm):
        return False
    result = run_ssh(
        vm.ssh_host,
        "awk '$3 == \"lustre\" && $1 ~ /:\\// {print 1; exit}' /proc/mounts",
        timeout=10,
        retry_connect=False,
    )
    if result.returncode:
        raise ValueError(
            f"{vm.name}: could not determine mount state, use --mount or --no-mount"
        )
    return bool(result.stdout.strip() == "1")


def has_real_nids(vm: VMInfo) -> bool:
    """Whether a mount on *vm* has real NIDs; one that is down cannot say."""
    if not is_running(vm):
        return False
    r = run_ssh(vm.ssh_host, real_nids.READ, timeout=10, retry_connect=False)
    if r.returncode:
        raise ValueError(f"{vm.name}: cannot read {real_nids.CONF}")
    return real_nids.SAID in r.stdout.split()


def settings(vm: VMInfo) -> Record:
    if (
        vm.fork_ram
        or vm.spare_disks
        or vm.remote_host
        or vm.host_node >= 0
        or vm.disk_dir
        or vm.shmrdma not in ("", "auto")
    ):
        raise ValueError(
            f"{vm.name}: host-specific placement cannot be exported"
        )
    result: Record = dict(
        vcpus=vm.vcpus,
        memory_mib=vm.mem,
        root_mib=vm.root_size // MIB,
        disk_mib=vm.disk_size // MIB,
        disk_cache=vm.cache_mode,
        backend=vm.backend or "native",
        eth0_speed=DEFAULT_SPEED if vm.eth0_speed is None else vm.eth0_speed,
        page_reporting=page_reporting.wanted(vm),
        guest_reclaim=guest_reclaim.wanted(vm),
        kdump=host_dump.kdump_wanted(vm),
        pin=vcpu_pin.wanted(vm, note=False),
        l3_bind=l3_bind.wanted(vm, note=False),
    )
    for key in (
        "machine",
        "kernel_args",
        "no_ksm",
        "numa_nodes",
        "numa_dist",
        "p2pmem",
        "ost_pi",
        "disk_prealloc",
        "nesting",
        "disable_nesting",
    ):
        if value := getattr(vm, key):
            result[key] = value
    if vm.shmrdma:
        result["shmrdma"] = True
    if vm.init_on_free is not None:
        result["init_on_free"] = vm.init_on_free
    return result


def _deploy(vm: VMInfo) -> Record:
    if vm.setup_source:
        rec = json.loads(vm.setup_source)
        if rec.get("unsupported"):
            raise ValueError(
                f"{vm.name}: deployment has nonportable build or disk options"
            )
        return dict(rec)
    if vm.build_path or vm.last_deploy:
        # Never infer a deployed revision from the current checkout.
        return {"lustre": {"kind": "build", "source": ATTACHMENT.copy()}}
    return {"lustre": {"kind": "image"}}


def _last_settings(vm: VMInfo, deploy: Record) -> ClusterInfo:
    """*vm* with the settings of its last deploy: those on record, or else
    what its cfg/local.sh has.  Without either, what *deploy*, the record of
    its Lustre, has of that deploy's options."""
    has = one_node(vm)
    deployed = deploy["lustre"]["kind"] != "image"
    if not has.fstype and deployed and is_running(vm):
        with contextlib.suppress(
            OSError, RuntimeError, subprocess.SubprocessError
        ):
            text = read_local_sh(vm.ssh_host, _os_family_for_vm(vm))
            has.set(local_sh.settings(text, single=True))
    if not has.fstype:
        has.fstype = deploy.get("backend", "ldiskfs")
        has.ost_count = deploy.get("ost_count", 0)
        if deployed:
            print(
                f"warning: {vm.name}: its backends and OST count are not on "
                f"record, and the guest cannot be asked.  The export has the "
                f"--fstype and --ost-count of the last deploy; if the VM may "
                f"have others, start it and export it again",
                file=sys.stderr,
            )
    return has


def hashes(kernel: Path, image: Path, cache: dict[Path, str]) -> Record:
    paths = {"kernel_sha256": kernel, "image_sha256": image}
    if initrd := kernel_store.initramfs_for(kernel):
        paths["initramfs_sha256"] = initrd
    for p in paths.values():
        if p not in cache:
            cache[p] = file_hash(p)
    return {key: cache[p] for key, p in paths.items()}


def _build(vm: VMInfo, deploy: Record, cache: dict[Path, str]) -> Record:
    kernel, image = Path(vm.kernel), Path(vm.image)
    if not vm.kernel or not vm.image:
        raise ValueError(f"{vm.name}: missing kernel or base image")
    if vm.image_id and image_store.image_identity(image) != vm.image_id:
        raise ValueError(f"{vm.name}: base image changed since creation")
    if vm.kernel_id and kernel_store.kernel_identity(kernel) != vm.kernel_id:
        raise ValueError(f"{vm.name}: kernel changed since creation")
    if deploy["lustre"]["kind"] == "bundled":
        path = Path(vm.build_path)
        if not (path / ".ltvm-snapshot.json").is_file():
            raise ValueError(f"{vm.name}: missing bundled snapshot")
        if path not in cache:
            cache[path] = tree_hash(path, source_files(path))
        deploy["lustre"]["snapshot_sha256"] = cache[path]
    build = dict(
        target=vm.os_id,
        arch=vm.arch,
        variant=vm.variant,
        kernel=kernel.parent.name,
        lustre=deploy["lustre"],
        **hashes(kernel, image, cache),
    )
    tag_path = release_tag_file(kernel.parents[2], vm.kver, vm.variant)
    if tag_path.is_file() and (tag := tag_path.read_text().strip()):
        build["release"] = dict(tag=tag, version=vm.kver)
    return build


def describe(
    name: str,
    mount: bool | None = None,
    *,
    sources: dict[str, Path] | None = None,
    vms: dict[str, VMInfo] | None = None,
) -> Record:
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", name):
        raise ValueError("invalid VM or cluster name")
    cluster = None
    try:
        cluster = ClusterInfo.load(name)
    except ClusterNotFound:
        pass
    if cluster and cluster.ram:
        raise ValueError(
            f"{name}: its OSTs are in RAM, which no import sets up; deploy "
            f"it without --ram-osts first"
        )
    members = cluster.get_nodes() if cluster else [ClusterNode(name, [])]
    if not members:
        raise ValueError("empty cluster")
    ids = {
        n.name: n.name.removeprefix(name + "-") if cluster else "vm"
        for n in members
    }
    nodes = []
    builds: dict[str, Record] = {}
    origins: dict[str, tuple[str, str, str]] = {}
    defaults: Record = {}
    cache: dict[Path, str] = {}
    fs: Record = dict(
        initial="fresh", configured=False, mounted=False, backend="ldiskfs"
    )
    seen_mounts = set()
    for member in members:
        vm = VMInfo.load(member.name)
        if not cluster and (vm.share_disks or vm.disks_from):
            raise ValueError("export the cluster that owns the shared disks")
        opts = settings(vm)
        if defaults:
            for k in opts.keys() | defaults.keys():
                if k != "build" and opts.get(k) != defaults.get(k):
                    raise ValueError(
                        f"{member.name}: cluster create needs a common {k}"
                    )
        dep = _deploy(vm)
        build = _build(vm, dep, cache)
        source = build["lustre"].get("source", {})
        legacy = source.get("kind") == "attachment" and not source.get(
            "tree_sha256"
        )
        origin = (
            (vm.build_path or vm.name) if legacy else "",
            dep.get("stage_id", ""),
            dep.get("zfs_id", ""),
        )
        key = next(
            (
                k
                for k, b in builds.items()
                if build == b and origins[k] == origin
            ),
            "",
        )
        if not key:
            key = f"b{len(builds) + 1}"
            builds[key] = build
            origins[key] = origin
            if vms is not None:
                vms[key] = vm
            if sources is not None and vm.build_path:
                sources[key] = Path(vm.build_path)
        if not defaults:
            defaults = {**opts, "build": key}
        node: Record = dict(
            id=ids[vm.name],
            roles=member.roles,
            mdts=member.mdt_disks if cluster else vm.mdt_disks,
            osts=member.ost_disks if cluster else vm.ost_disks,
        )
        if key != defaults["build"]:
            node["build"] = key
        if member.mgt_disk:
            node["mgt_disk"] = True
        if member.failover_for:
            node["failover_for"] = ids[member.failover_for]
        if vm.nics:
            node["nics"] = [portable_nic(str(n)) for n in vm.nics]
        if vm.nvme_sizes:
            node["nvme_mib"] = [s // MIB for s in vm.nvme_sizes]
        nodes.append(node)
        if mount is None and (not cluster or member.is_client):
            seen_mounts.add(mounted(vm))
        if not cluster:
            has = _last_settings(vm, dep)
            fs.update(backend=has.fstype, ost_count=has.ost_count)
            # Only if set, as an older ltvm refuses them for a VM.
            if has.fstypes:
                fs["backends"] = has.fstypes
            if has.ip_family == "ipv6":
                fs["ip_family"] = has.ip_family
    if len(seen_mounts) > 1:
        raise ValueError(
            "clients disagree about mount state, use --mount or --no-mount"
        )
    fs["mounted"] = bool(True in seen_mounts if mount is None else mount)
    # Only if on, as an older ltvm refuses what it does not know.
    if fs["mounted"] and any(
        has_real_nids(VMInfo.load(n.name)) for n in members
    ):
        fs["real_nids"] = True
    fs["configured"] = fs["mounted"] or any(
        b["lustre"]["kind"] != "image" for b in builds.values()
    )
    if cluster:
        fs.update(
            configured=fs["configured"]
            or bool(cluster.fstype or cluster.ip_family),
            backend=cluster.fstype or "ldiskfs",
            backends=cluster.fstypes,
            ip_family=cluster.ip_family or "ipv4",
            ost_count=cluster.ost_count,
            mdt_placement=cluster.mdt_placement or "round-robin",
        )
    doc = dict(
        schema=SCHEMA,
        exporter=dict(
            ltvm=__version__,
            qemu=qemu_build(
                "whpx" if defaults.get("backend") == "whpx" else vm.arch
            ),
        ),
        kind="cluster" if cluster else "vm",
        builds=builds,
        defaults=defaults,
        nodes=nodes,
        filesystem=fs,
    )
    validate(doc)
    return doc


def attach_sources(
    doc: Record, paths: dict[str, Path], directory: Path
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for key, build in doc["builds"].items():
        source = build["lustre"].get("source", {})
        if source.get("kind") == "attachment":
            if key not in paths:
                raise ValueError(f"{key}: source tree unavailable")
            source["file"] = f"{key}-source.tar.gz"
            save_source(
                paths[key],
                directory / source["file"],
                source.get("tree_sha256", ""),
            )
