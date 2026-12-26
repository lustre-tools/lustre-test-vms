"""Plan a portable setup using this checkout's existing lifecycle commands."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import vm_state
from .cli import GITHUB_REPO
from .qemu_run import newest_machine
from .release_package import _manifest_name
from .setup_export import hashes
from .setup_schema import NAME, Record, validate
from .setup_source import (
    PUBLIC,
    checkout,
    source_files,
    tree_hash,
    unpack_source,
)
from .vm_cluster import _ltvm, _sudo_prefix
from .vm_state import VMInfo, VMNotFound, resolve_os_artifacts


def _names(nodes: list[Record], prefix: str, single: bool) -> dict[str, str]:
    names = {
        n["id"]: prefix if single else prefix + "-" + n["id"] for n in nodes
    }
    for name in {prefix, *names.values()}:
        if not re.fullmatch(NAME["pattern"], name):
            raise ValueError(f"invalid or overlong name {name!r}")
        if (vm_state.SOCKETS / f"{name}.cluster").exists():
            raise FileExistsError(f"cluster {name} already exists")
        try:
            VMInfo.load(name)
        except VMNotFound:
            continue
        raise FileExistsError(f"VM {name} already exists")
    return names


def available(nodes: list[Record], single: bool) -> str:
    for i in range(1, 10000):
        prefix = f"co{i}" + ("-single" if single else "")
        try:
            _names(nodes, prefix, single)
            return prefix
        except FileExistsError:
            continue
    raise ValueError("no free name, use --name")


def create_command(
    doc: Record, nodes: list[Record], name: str, names: dict[str, str]
) -> list[str]:
    d = doc["defaults"]
    b = doc["builds"][d["build"]]
    cluster = doc["kind"] == "cluster"
    cmd = ["cluster", "create"] if cluster else ["create"]
    cmd.extend([name, b["target"]])
    options = [
        "--arch",
        b["arch"],
        "--kernel",
        b["kernel"],
        "--variant",
        b["variant"],
        "--vcpus",
        str(d["vcpus"]),
        "--mem",
        str(d["memory_mib"]),
        "--root-size",
        f"{d['root_mib']}M",
        "--disk-size",
        f"{d['disk_mib']}M",
        "--disk-cache",
        d["disk_cache"],
    ]
    if not cluster:
        options.append("--require-new")
    for key in (
        "backend",
        "eth0_speed",
        "numa_nodes",
        "numa_dist",
        "ost_pi",
        "kernel_args",
        "p2pmem",
        "disk_prealloc",
    ):
        if key in d:
            options.append(f"--{key.replace('_', '-')}={d[key]}")
    for key in ("shmrdma", "no_ksm", "nesting", "disable_nesting"):
        if d.get(key):
            options.append("--" + key.replace("_", "-"))
    for key in ("kdump", "pin", "l3_bind", "guest_reclaim", "page_reporting"):
        if key in d:
            options.append(
                ("--" if d[key] else "--no-") + key.replace("_", "-")
            )
    common = nodes[0].get("nics", [])
    same_nics = all(n.get("nics", []) == common for n in nodes)
    if same_nics:
        for nic in common:
            options += ["--nic", nic]
    for n in nodes:
        vm = names[n["id"]]
        if not cluster:
            options += [
                "--mdt-disks",
                str(n["mdts"]),
                "--ost-disks",
                str(n["osts"]),
            ]
        elif primary := n.get("failover_for"):
            options += ["--failover", f"{vm}={names[primary]}"]
            continue
        else:
            spec = "+".join(n["roles"]) + ":" + vm
            for count in (n["mdts"], n["osts"]):
                if count:
                    spec += f":{count}"
            cmd.append(spec)
            if n.get("mgt_disk"):
                options.append("--mgt-disk")
            other = doc["builds"][n["build"]]
            for field_name in ("target", "kernel", "variant"):
                if (
                    other[field_name] != b[field_name]
                    or other["target"] != b["target"]
                ):
                    options += [
                        "--node-" + field_name,
                        f"{vm}={other[field_name]}",
                    ]
            if not same_nics:
                for nic in n.get("nics", []):
                    options += ["--node-nic", f"{vm}={nic}"]
        for size in n.get("nvme_mib", []):
            options += (
                ["--node-nvme", f"{vm}={size}M"]
                if cluster
                else ["--nvme", f"{size}M"]
            )
    return cmd + options


def deploy_commands(
    doc: Record,
    nodes: list[Record],
    name: str,
    names: dict[str, str],
    trees: dict[str, Path],
) -> list[list[str]]:
    cluster = doc["kind"] == "cluster"
    fs = doc["filesystem"]
    out = []
    opts = []
    if fs.get("ost_count"):
        opts += ["--ost-count", str(fs["ost_count"])]
    if cluster:
        opts += [
            "--ip-family",
            fs.get("ip_family", "ipv4"),
            "--mdt-placement",
            fs.get("mdt_placement", "round-robin"),
        ]
    for key, build in doc["builds"].items():
        lustre = build["lustre"]
        if key not in trees and lustre["kind"] == "image":
            continue
        cmd = (
            ["cluster", "deploy", name] if cluster else ["deploy-lustre", name]
        )
        if key in trees:
            cmd += ["--build", str(trees[key])]
        if cluster and len(doc["builds"]) > 1:
            for n in nodes:
                if n["build"] == key:
                    cmd += ["--node", names[n["id"]]]
        cmd += opts + ["--fstype", fs["backend"]]
        for role, backend in fs.get("backends", {}).items():
            cmd += [f"--{role}-fstype", backend]
        if cfg := lustre.get("configure"):
            cmd.append("--configure=" + shlex.join(cfg))
        if zfs := lustre.get("zfs_version"):
            cmd += ["--zfs-version", zfs]
        out.append(cmd)
    if cluster and not out and fs["configured"]:
        out.append(["cluster", "deploy", name, "--image-lustre", *opts])
    if fs["mounted"]:
        out.append(
            ["cluster", "llmount", name] if cluster else ["llmount", name]
        )
    return out


def _run(cmd: list[str], *, artifacts: Path | None = None) -> None:
    sudo = _sudo_prefix() if cmd[:2] == ["cluster", "create"] else []
    if artifacts:
        sudo = [*sudo, "env", f"LTVM_ARTIFACTS_DIR={artifacts}"]
    print("+ ltvm " + shlex.join(cmd), file=sys.stderr, flush=True)
    subprocess.run(
        [*sudo, *_ltvm(), "--no-update", *cmd], check=True, stdout=sys.stderr
    )


def _artifacts(b: Record, cache: dict[Path, str]) -> list[str]:
    target, arch, kernel, variant = (
        b[k] for k in ("target", "arch", "kernel", "variant")
    )
    try:
        a = resolve_os_artifacts(target, arch, kernel, variant)
    except FileNotFoundError:
        release = b.get("release")
        if not release:
            raise ValueError(
                f"missing {target}/{kernel} artifacts and no release tag"
            ) from None
        filename = _manifest_name(target, arch, release["version"], variant)
        url = f"https://github.com/{GITHUB_REPO}/releases/download/{release['tag']}/{filename}"
        return [
            "target",
            "fetch",
            target,
            "--arch",
            arch,
            "--variant",
            variant,
            "--url",
            url,
        ]
    if a.kernel.parent.name != kernel:
        raise ValueError(
            f"expected exact kernel {kernel}, found {a.kernel.parent.name}"
        )
    actual = hashes(a.kernel, a.image, cache)
    for key in ("kernel_sha256", "image_sha256", "initramfs_sha256"):
        if actual.get(key) != b.get(key):
            raise ValueError(
                f"{target}/{kernel}: {key} mismatch, refusing substitution"
            )
    if b["lustre"]["kind"] == "bundled":
        from .cli.deploy import _bundled_snapshot
        from .target_config import TargetConfig

        path = _bundled_snapshot(
            TargetConfig(target, arch=arch, variant=variant), kernel, variant
        )
        if not path:
            raise ValueError(f"{target}/{kernel}: missing bundled Lustre")
        if path not in cache:
            cache[path] = tree_hash(path, source_files(path))
        if cache[path] != b["lustre"]["snapshot_sha256"]:
            raise ValueError(f"{target}/{kernel}: bundled snapshot mismatch")
    return []


def _bindings(values: list[str], keys: list[str], flag: str) -> dict[str, Path]:
    result = {}
    for value in values:
        key, sep, path = value.partition("=")
        if not sep:
            if len(keys) != 1:
                raise ValueError(f"{flag} needs BUILD=PATH")
            key, path = keys[0], value
        if key not in keys or key in result or not path:
            raise ValueError(f"{flag}: invalid or duplicate build {key!r}")
        result[key] = Path(path).expanduser().resolve()
    return result


@dataclass
class Plan:
    name: str
    create: list[str]
    fetch: list[list[str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    trees: dict[str, Path] = field(default_factory=dict)
    attachments: dict[str, Path] = field(default_factory=dict)
    sources: dict[str, Record] = field(default_factory=dict)
    after: list[list[str]] = field(default_factory=list)


def _check_tree(tree: Path) -> bool:
    return all(
        (tree / name).exists() for name in ("configure.ac", "lustre", "lnet")
    )


def plan(
    doc: Record,
    name: str,
    *,
    directory: Path | None = None,
    source: list[str] | None = None,
    lustre_tree: list[str] | None = None,
    offline: bool = False,
) -> Plan:
    nodes = validate(doc)
    names = _names(nodes, name, doc["kind"] == "vm")
    p = Plan(name, create_command(doc, nodes, name, names))
    builds = doc["builds"]
    p.trees = _bindings(lustre_tree or [], list(builds), "--lustre-tree")
    attachments = [
        key
        for key, b in builds.items()
        if b["lustre"].get("source", {}).get("kind") == "attachment"
        and key not in p.trees
    ]
    files = _bindings(source or [], attachments, "--source")
    cache: dict[Path, str] = {}
    machine = doc["defaults"].get("machine")
    if machine and doc["defaults"].get("backend", "native") == "native":
        current = newest_machine(next(iter(builds.values()))["arch"])
        if current != machine:
            p.problems.append(
                f"requires QEMU machine {machine}, host would use {current or 'default'}"
            )
    if offline:
        if source or lustre_tree:
            raise ValueError("source overrides require a thin description")
        return p
    for key, b in builds.items():
        try:
            fetch = _artifacts(b, cache)
            if fetch and fetch not in p.fetch:
                p.fetch.append(fetch)
        except (ValueError, OSError) as e:
            p.problems.append(str(e))
        if key in p.trees:
            if not _check_tree(p.trees[key]):
                p.problems.append(f"{key}: not a Lustre tree: {p.trees[key]}")
        elif b["lustre"]["kind"] == "build":
            src = b["lustre"]["source"]
            p.sources[key] = src
            p.trees[key] = Path(f"<{key}-source>")
            if src["kind"] == "attachment":
                path = files.get(key)
                if not path and directory and src.get("tree_sha256"):
                    path = directory / src["file"]
                if path and path.is_file():
                    p.attachments[key] = path
                else:
                    p.problems.append(
                        f"{key}: need {src['file']}, supply --source {key}=FILE "
                        f"or --lustre-tree {key}=DIR"
                    )
            elif src["repo"] not in PUBLIC:
                p.problems.append(
                    f"{key}: supply --lustre-tree for non-upstream source"
                )
    p.after = deploy_commands(doc, nodes, name, names, p.trees)
    return p


def execute(doc: Record, p: Plan) -> None:
    if p.problems:
        raise ValueError("\n".join(p.problems))
    for cmd in p.fetch:
        _run(cmd)
    if p.fetch:
        cache: dict[Path, str] = {}
        for b in doc["builds"].values():
            if _artifacts(b, cache):
                raise ValueError(
                    "fetched release lacks the requested kernel or image"
                )
    for key, src in p.sources.items():
        root = Path.home() / ".cache" / "ltvm" / "sources"
        root.mkdir(parents=True, exist_ok=True)
        tree = Path(tempfile.mkdtemp(prefix=p.name + "-", dir=root))
        try:
            if key in p.attachments:
                unpack_source(
                    p.attachments[key], tree, src.get("tree_sha256", "")
                )
            else:
                checkout(src, tree)
            if not _check_tree(tree):
                raise ValueError(f"{key}: incomplete Lustre source tree")
        except BaseException:
            shutil.rmtree(tree, ignore_errors=True)
            raise
        p.trees[key] = tree
    nodes = validate(doc)
    names = _names(nodes, p.name, doc["kind"] == "vm")
    _run(p.create)
    for cmd in deploy_commands(doc, nodes, p.name, names, p.trees):
        _run(cmd)
