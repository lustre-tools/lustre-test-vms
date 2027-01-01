"""Offline ltvm packages. Only the manifest describes the guest layout."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import IO

from . import artifact_lock, kernel_store, shmrdma
from .cli.util import release_tag_file
from .lustre_build import read_staging_meta, staging_lock, staging_path
from .paths import load_meta_safe
from .setup_schema import (
    BOOL,
    HASH,
    NAME,
    NUMBER,
    TEXT,
    TOKEN,
    Record,
    _check,
    choices,
    obj,
    validate,
)
from .setup_source import (
    deployed_id,
    file_hash,
    identify,
    source_files,
    tree_hash,
)
from .vm_state import VMInfo

VERSION = "ltvm-archive/1"
PREFIX = "blobs/sha256/"
TREE_ROLES = {"source", "lustre", "zfs"}
MAX_JSON = 4 * 1024 * 1024
BLOB = obj({"sha256": HASH, "bytes": NUMBER}, "sha256 bytes")
FILES = obj(
    {k: BLOB for k in ("kernel", "image", "initramfs", *TREE_ROLES)},
    "kernel image",
)
ENTRY = obj(
    {
        "kernel_version": TOKEN,
        "kernel_vmlinux_id": TEXT,
        "source_tree_sha256": HASH,
        "shmrdma_kmod": BOOL,
        "shmrdma_nic_tags": BOOL,
        "p2pmem_kmod": BOOL,
        "files": FILES,
    },
    "kernel_version files",
)
INDEX = obj(
    {
        "schema": choices(VERSION),
        "setup_sha256": HASH,
        "builds": dict(
            type="object", propertyNames=NAME, additionalProperties=ENTRY
        ),
    },
    "schema setup_sha256 builds",
)


def _copy(stream: IO[bytes], dest: IO[bytes] | None) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
        h.update(chunk)
        if dest is not None:
            dest.write(chunk)
    return h.hexdigest()


def _blob(z: zipfile.ZipFile, path: Path, digest: str = "") -> Record:
    digest = digest or file_hash(path)
    key = PREFIX + digest
    size = path.stat().st_size
    if key not in z.NameToInfo:
        with (
            path.open("rb") as stream,
            z.open(key, "w", force_zip64=True) as dest,
        ):
            if _copy(stream, dest) != digest:
                raise ValueError(f"{path.name} changed during export")
    if z.getinfo(key).file_size != size:
        raise ValueError("file size changed during export")
    return dict(bytes=size, sha256=digest)


def _tree(z: zipfile.ZipFile, tree: Path, *, source: bool = False) -> Record:
    with tempfile.TemporaryDirectory(prefix="ltvm-pack-") as tmp:
        path = Path(tmp) / "files.tar"
        names = (
            source_files(tree)
            if source
            else sorted(p.relative_to(tree) for p in tree.rglob("*"))
        )
        with tarfile.open(path, "w", dereference=False) as tar:
            for name in names:
                if name.parts[0].startswith(".ltvm-"):
                    continue
                member = tar.gettarinfo(str(tree / name), str(name))
                if not (
                    member.isfile()
                    or member.isdir()
                    or member.islnk()
                    or member.issym()
                ):
                    raise ValueError(
                        f"{name}: expected a file, directory or link"
                    )
                member.uid = member.gid = 0
                member.uname = member.gname = ""
                if member.isfile():
                    with (tree / name).open("rb") as f:
                        tar.addfile(member, f)
                else:
                    tar.addfile(member)
        return _blob(z, path)


def _payloads(z: zipfile.ZipFile, vm: VMInfo, b: Record) -> Record:
    kernel, image = Path(vm.kernel), Path(vm.image)
    kver = (load_meta_safe(kernel.parent / "meta.json") or {}).get(
        "kernel_version"
    )
    if not kver or (vm.kver and vm.kver != kver):
        raise ValueError(f"{vm.name}: missing or changed kernel version")
    files = dict(
        kernel=_blob(z, kernel, b["kernel_sha256"]),
        image=_blob(z, image, b["image_sha256"]),
    )
    if initrd := kernel_store.initramfs_for(kernel):
        files["initramfs"] = _blob(z, initrd, b["initramfs_sha256"])
    entry: Record = dict(
        kernel_version=kver,
        shmrdma_kmod=shmrdma.image_has_kmod(image),
        shmrdma_nic_tags=bool(shmrdma.image_has_nic_tags(image)),
        p2pmem_kmod=bool(shmrdma.image_has_p2pmem(image)),
        files=files,
    )
    lustre = b["lustre"]
    if lustre["kind"] == "image":
        return entry
    record = json.loads(vm.setup_source or "{}")
    tree = Path(vm.build_path)
    if not vm.build_path:
        raise ValueError(f"{vm.name}: missing build path")
    if lustre["kind"] == "bundled":
        stage = tree
    else:
        source = lustre["source"]
        stage = staging_path(
            tree, vm.os_id, arch=vm.arch, kernel=b["kernel"], variant=vm.variant
        )
        if not record.get("packed") and (
            not record.get("stage_id")
            or source != identify(tree)
            or source.get("kind") == "attachment"
            and not source.get("tree_sha256")
        ):
            raise ValueError(
                f"{vm.name}: need a verified source and staging, rebuild and redeploy"
            )
        if record.get("packed") and tree_hash(
            tree, source_files(tree)
        ) != record.get("packed_source"):
            raise ValueError(f"{vm.name}: imported source tree changed")
        entry["source_tree_sha256"] = tree_hash(tree, source_files(tree))
        files["source"] = _tree(z, tree, source=True)
        if not record.get("packed") and identify(tree) != source:
            raise ValueError("source changed during export")
    lock = (
        artifact_lock.using(stage)
        if lustre["kind"] == "bundled"
        else staging_lock(stage, exclusive=False)
    )
    with lock:
        if not stage.is_dir() or not any(stage.rglob("*.ko")):
            raise ValueError(f"{vm.name}: no staged modules")
        if not record.get("stage_id") or record["stage_id"] != deployed_id(
            stage
        ):
            raise ValueError(
                f"{vm.name}: staged Lustre changed, redeploy before export"
            )
        meta = read_staging_meta(stage) or {}
        if build_id := meta.get("kernel_vmlinux_id"):
            entry["kernel_vmlinux_id"] = build_id
        files["lustre"] = _tree(z, stage)
        if lustre.get("zfs_version"):
            from .target_config import TargetConfig
            from .zfs_build import find_zfs_staging

            if record.get("packed"):
                zfs = tree.parent / "zfs"
            else:
                tc = TargetConfig(vm.os_id, arch=vm.arch, variant=vm.variant)
                zfs = find_zfs_staging(
                    tc,
                    b["kernel"],
                    lustre["zfs_version"],
                    recorded=meta.get("zfs_dir"),
                )
            if not record.get("zfs_id") or record["zfs_id"] != deployed_id(zfs):
                raise ValueError(
                    f"{vm.name}: staged ZFS changed, redeploy before export"
                )
            files["zfs"] = _tree(z, zfs)
    return entry


def write_archive(path: Path, doc: Record, vms: dict[str, VMInfo]) -> None:
    setup = (json.dumps(doc, indent=2) + "\n").encode()
    index: Record = dict(
        schema=VERSION,
        setup_sha256=hashlib.sha256(setup).hexdigest(),
        builds={},
    )
    with tempfile.TemporaryDirectory(
        dir=path.parent, prefix=".ltvm-export-"
    ) as tmp:
        archive = Path(tmp) / "package"
        with zipfile.ZipFile(
            archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as z:
            z.writestr("setup.json", setup)
            for key, b in doc["builds"].items():
                print(
                    f"Packing {key}: {b['target']} {b['kernel']} ({b['lustre']['kind']})",
                    file=sys.stderr,
                )
                vm = vms[key]
                with artifact_lock.using(Path(vm.kernel)):
                    index["builds"][key] = _payloads(z, vm, b)
            _check(index, INDEX, "index")
            z.writestr("index.json", json.dumps(index, indent=2))
        with zipfile.ZipFile(archive) as check:
            inspect(check)
        os.chmod(archive, 0o600)
        try:
            os.link(archive, path)
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as dest:
                try:
                    with archive.open("rb") as src:
                        shutil.copyfileobj(src, dest, 1024 * 1024)
                    dest.flush()
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise


def _metadata(z: zipfile.ZipFile, name: str) -> bytes:
    if name not in z.NameToInfo or z.getinfo(name).file_size > MAX_JSON:
        raise ValueError(f"missing or oversized {name}")
    return z.read(name)


def inspect(z: zipfile.ZipFile) -> tuple[Record, Record]:
    from .cli.portable import _unique

    if len(set(z.namelist())) != len(z.infolist()):
        raise ValueError("duplicate archive member")
    data = _metadata(z, "setup.json")
    doc = json.loads(data, object_pairs_hook=_unique)
    validate(doc)
    index = json.loads(_metadata(z, "index.json"), object_pairs_hook=_unique)
    _check(index, INDEX, "index")
    if hashlib.sha256(data).hexdigest() != index["setup_sha256"]:
        raise ValueError("setup.json digest mismatch")
    if index["builds"].keys() != doc["builds"].keys():
        raise ValueError("archive build list mismatch")
    expected = {"index.json", "setup.json"}
    locations: dict[tuple[str, ...], str] = {}
    versions: dict[tuple[str, ...], tuple[str, str]] = {}
    for key, b in doc["builds"].items():
        entry = index["builds"][key]
        files = entry["files"]
        identity = (b["target"], b["arch"], b["kernel"])
        boot = (entry["kernel_version"], b.get("initramfs_sha256", ""))
        if versions.setdefault(identity, boot) != boot:
            raise ValueError(f"{key}: conflicting kernel metadata")
        roles = {"image", "kernel"}
        if b.get("initramfs_sha256"):
            roles.add("initramfs")
        lustre = b["lustre"]
        if lustre["kind"] != "image":
            roles.add("lustre")
        if lustre["kind"] == "build":
            roles.add("source")
            source_digest = index["builds"][key].get("source_tree_sha256")
            if not source_digest or source_digest != lustre["source"].get(
                "tree_sha256", source_digest
            ):
                raise ValueError(f"{key}: source identity mismatch")
        if lustre.get("zfs_version"):
            roles.add("zfs")
        if set(files) != roles:
            raise ValueError(f"{key}: missing or unexpected archive payload")
        for role, blob in files.items():
            digest = blob["sha256"]
            if role not in TREE_ROLES:
                if digest != b[role + "_sha256"]:
                    raise ValueError(f"{key}: {role} digest mismatch")
                slot = (
                    b["target"],
                    b["arch"],
                    b["kernel"],
                    role,
                    b["variant"] if role == "image" else "",
                )
                if locations.setdefault(slot, digest) != digest:
                    raise ValueError(f"{key}: conflicting {role} builds")
            name = PREFIX + digest
            if (
                name not in z.NameToInfo
                or z.getinfo(name).file_size != blob["bytes"]
            ):
                raise ValueError(f"{key}: missing or truncated {role}")
            expected.add(name)
    if set(z.namelist()) != expected:
        raise ValueError("unexpected files in archive")
    return doc, index


def _extract_tree(path: Path, dest: Path, *, zfs: bool = False) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise ValueError(
            "archive trees require Python with tarfile.data_filter"
        )
    dest.mkdir(parents=True)
    with tarfile.open(path, "r:") as tar:
        for member in tar:
            parts = Path(member.name).parts
            if (
                not parts
                or ".." in parts
                or ".git" in parts
                or parts[0].startswith(".ltvm-")
                or Path(member.name).is_absolute()
            ):
                raise ValueError("invalid archive tree path")
            # ZED installs absolute links relative to the guest root.
            if zfs and member.issym() and os.path.isabs(member.linkname):
                member.linkname = os.path.relpath(
                    member.linkname, Path("/") / Path(member.name).parent
                )
            tar.extract(member, dest, filter="data")


def materialize(
    z: zipfile.ZipFile, doc: Record, index: Record, root: Path | None
) -> None:
    """Check each blob once. A dry run reads it without writing to disk."""
    seen: set[str] = set()
    for key, b in doc["builds"].items():
        entry = index["builds"][key]
        for role, blob in entry["files"].items():
            digest = blob["sha256"]
            if digest in seen:
                continue
            seen.add(digest)
            with z.open(PREFIX + digest) as stream:
                if root:
                    with (root / digest).open("xb") as out:
                        actual = _copy(stream, out)
                else:
                    actual = _copy(stream, None)
            if actual != digest:
                raise ValueError(f"{key}: {role} checksum mismatch")
    if not root:
        return
    for key, b in doc["builds"].items():
        entry = index["builds"][key]
        base = root / "artifacts" / b["target"] / b["arch"]
        kernel = base / "kernels" / b["kernel"]
        image = base / "images" / b["kernel"]
        if b["variant"] != "base":
            image /= b["variant"]
        for path in (kernel, image):
            path.mkdir(parents=True, exist_ok=True)
        kver = entry["kernel_version"]
        if release := b.get("release"):
            tag = release_tag_file(base, kver, b["variant"])
            tag.parent.mkdir(exist_ok=True)
            tag.write_text(release["tag"] + "\n")
        (kernel / "meta.json").write_text(json.dumps({"kernel_version": kver}))
        (image / "meta.json").write_text(
            json.dumps({k: v for k, v in entry.items() if k != "files"})
        )
        paths = {
            "kernel": kernel / "vmlinuz",
            "image": image / "base.ext4",
            "initramfs": kernel / f"initramfs-{kver}.img",
        }
        tree = root / "builds" / key / "source"
        for role, blob in sorted(
            entry["files"].items(), key=lambda item: item[0] != "source"
        ):
            path = root / blob["sha256"]
            if role in paths:
                if not paths[role].exists():
                    os.link(path, paths[role])
                continue
            dest = tree.parent / role
            if role == "lustre" and b["lustre"]["kind"] == "build":
                dest = staging_path(
                    tree,
                    b["target"],
                    arch=b["arch"],
                    kernel=b["kernel"],
                    variant=b["variant"],
                )
            _extract_tree(path, dest, zfs=role == "zfs")
            if role == "source":
                if (
                    tree_hash(tree, source_files(tree))
                    != entry["source_tree_sha256"]
                ):
                    raise ValueError(f"{key}: source tree mismatch")
            if role == "lustre" and b["lustre"]["kind"] == "bundled":
                (dest / ".ltvm-snapshot.json").write_text(
                    json.dumps({"kernel": b["kernel"]})
                )
                if (
                    tree_hash(dest, source_files(dest))
                    != b["lustre"]["snapshot_sha256"]
                ):
                    raise ValueError(f"{key}: bundled snapshot mismatch")
            if role == "lustre" and "kernel_vmlinux_id" in entry:
                (dest / ".ltvm-staging-meta.json").write_text(
                    json.dumps(
                        {"kernel_vmlinux_id": entry["kernel_vmlinux_id"]}
                    )
                )
            if role == "lustre" and not any(dest.rglob("*.ko")):
                raise ValueError(f"{key}: no Lustre modules")
    for digest in seen:
        (root / digest).unlink()


def _deploy(
    doc: Record,
    root: Path,
    name: str,
    nodes: list[Record],
    names: dict[str, str],
) -> None:
    from time import time

    from . import lustre_mount, vm_cluster
    from .deploy import deploy_to_vm
    from .vm_commands import _os_family_for_vm
    from .vm_state import load_nodes

    fs = doc["filesystem"]
    made = load_nodes(name, doc["kind"])
    cluster = None if made.single else made
    families = {}
    records: dict[str, str] = {}
    with lustre_mount.working_on(made, "deploy"):
        for node in nodes:
            vm = VMInfo.load(names[node["id"]])
            families[vm.name] = _os_family_for_vm(vm)
            key = node["build"]
            b = doc["builds"][key]
            lustre = b["lustre"]
            if lustre["kind"] == "image":
                continue
            base = root / "builds" / key
            if lustre["kind"] == "build":
                tree = base / "source"
                stage = staging_path(
                    tree,
                    b["target"],
                    arch=b["arch"],
                    kernel=b["kernel"],
                    variant=b["variant"],
                )
            else:
                tree = stage = base / "lustre"
            deploy_to_vm(
                vm,
                stage,
                os_family=families[vm.name],
                zfs_staging=base / "zfs" if lustre.get("zfs_version") else None,
                fstype=None if cluster else fs["backend"],
                ost_count=None if cluster else fs.get("ost_count", 0),
                lnet=not cluster,
                lnet_required=not cluster and fs["mounted"],
            )
            if key not in records:
                records[key] = json.dumps(
                    dict(
                        lustre=lustre,
                        backend=fs["backend"],
                        ost_count=fs.get("ost_count", 0),
                        stage_id=deployed_id(stage),
                        zfs_id=deployed_id(base / "zfs")
                        if lustre.get("zfs_version")
                        else "",
                        packed=True,
                        packed_source=tree_hash(tree, source_files(tree))
                        if lustre["kind"] == "build"
                        else "",
                    )
                )
            try:
                vm.update_deploy(int(time()), str(tree), vm.kver, records[key])
            except PermissionError:
                print(
                    f"Warning: {vm.name}: Lustre installed but deploy metadata "
                    "could not be recorded. Run sudo -v before importing to record it.",
                    file=sys.stderr,
                )
        if cluster:
            ip = fs.get("ip_family", "ipv4")
            old = cluster.mdt_placement
            placement = fs.get("mdt_placement", "round-robin")
            cluster.mdt_placement = (
                "" if placement == "round-robin" else placement
            )
            vm_cluster._configure_cluster(
                cluster,
                cluster.get_nodes(),
                families,
                vm_cluster._cluster_os_family(families),
                fstype=fs["backend"],
                lnet=vm_cluster.probe_mgs_lnet(cluster, ip),
                ip_family=ip,
                ost_count=fs.get("ost_count", 0),
                ost_count_arg=fs.get("ost_count") or None,
                recorded_placement=old,
                prune=True,
                fstypes=fs.get("backends"),
            )


def restore(
    z: zipfile.ZipFile,
    doc: Record,
    index: Record,
    name: str,
    create: list[str],
    dry_run: bool,
) -> Path | None:
    from contextlib import redirect_stdout

    from .setup_import import _names, _run

    if dry_run:
        materialize(z, doc, index, None)
        return None
    cache = (
        Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        / "ltvm"
        / "imports"
    )
    cache.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=name + "-", dir=cache)).resolve()
    try:
        required = sum(f.file_size for f in z.infolist()) + sum(
            blob["bytes"]
            for entry in index["builds"].values()
            for role, blob in entry["files"].items()
            if role in TREE_ROLES
        )
        if required > shutil.disk_usage(cache).free:
            raise ValueError("not enough space to unpack the archive")
        materialize(z, doc, index, root)
        nodes = validate(doc)
        names = _names(nodes, name, doc["kind"] == "vm")
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    # The new overlays may already name these files if a later step fails.
    print(f"Imported files: {root}", file=sys.stderr)
    _run(create, artifacts=root / "artifacts")
    cluster = doc["kind"] == "cluster"
    fs = doc["filesystem"]
    if any(b["lustre"]["kind"] != "image" for b in doc["builds"].values()):
        with redirect_stdout(sys.stderr):
            _deploy(doc, root, name, nodes, names)
    elif cluster and fs["configured"]:
        from .setup_import import deploy_commands

        for cmd in deploy_commands(doc, nodes, name, names, {}):
            _run(cmd)
        return root
    if fs["mounted"]:
        _run(["cluster", "llmount", name] if cluster else ["llmount", name])
    return root
