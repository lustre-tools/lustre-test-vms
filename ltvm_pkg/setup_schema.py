"""The portable setup's JSON Schema and its cross-reference checks."""

from __future__ import annotations

import re
from typing import Any

from . import p2pmem
from .nic_spec import NicSpec
from .vm_state import DISK_CACHE_MODES, MDT_PLACEMENTS

Record = dict[str, Any]
SCHEMA = "ltvm-setup/1"
MAX_NODES = 4096


def obj(fields: Record, required: str = "") -> Record:
    return dict(
        type="object",
        properties=fields,
        required=required.split(),
        additionalProperties=False,
    )


def array(items: Record) -> Record:
    return dict(type="array", items=items)


def choices(*values: str) -> Record:
    return dict(type="string", enum=list(values))


def string(pattern: str) -> Record:
    return dict(type="string", pattern=f"^{pattern}$")


NAME = string(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
TOKEN = string(r"[a-zA-Z0-9][a-zA-Z0-9_.+~-]{0,254}")
TEXT = string(r"[^\x00-\x1f]*")
POSITIVE = dict(type="integer", minimum=1)
NUMBER = dict(type="integer", minimum=0)
BOOL = dict(type="boolean")
HASH = string("[a-f0-9]{64}")
SOURCE = obj(
    {
        "kind": choices("git", "attachment"),
        "repo": TEXT,
        "commit": string("[0-9a-f]{40}"),
        "ref": TEXT,
        "file": TOKEN,
        "tree_sha256": HASH,
    },
    "kind",
)
BUILD = obj(
    {
        "target": TOKEN,
        "arch": choices("x86_64", "aarch64"),
        "variant": TOKEN,
        "kernel": TOKEN,
        "kernel_sha256": HASH,
        "image_sha256": HASH,
        "initramfs_sha256": HASH,
        "release": obj({"tag": TOKEN, "version": TOKEN}, "tag version"),
        "lustre": obj(
            {
                "kind": choices("image", "build", "bundled"),
                "source": SOURCE,
                "configure": array(TEXT),
                "zfs_version": TOKEN,
                "version": TOKEN,
                "snapshot_sha256": HASH,
            },
            "kind",
        ),
    },
    "target arch variant kernel kernel_sha256 image_sha256 lustre",
)
DEFAULTS = obj(
    {
        "build": NAME,
        "vcpus": POSITIVE,
        "memory_mib": POSITIVE,
        "root_mib": POSITIVE,
        "disk_mib": POSITIVE,
        "disk_cache": choices(*DISK_CACHE_MODES),
        "disk_prealloc": choices("falloc", "full"),
        "ost_pi": choices("512", "4096", "mixed"),
        "p2pmem": TEXT,
        "kernel_args": TEXT,
        "numa_nodes": POSITIVE,
        "numa_dist": TEXT,
        "eth0_speed": NUMBER,
        "machine": TOKEN,
        "backend": choices("native", "whpx"),
        **{
            f: BOOL
            for f in (
                "shmrdma",
                "no_ksm",
                "page_reporting",
                "guest_reclaim",
                "init_on_free",
                "kdump",
                "pin",
                "l3_bind",
                "nesting",
                "disable_nesting",
            )
        },
    },
    "build vcpus memory_mib root_mib disk_mib disk_cache",
)
NODE = obj(
    {
        "id": NAME,
        "build": NAME,
        "roles": array(choices("mgs", "mds", "oss", "client", "failover")),
        "mdts": NUMBER,
        "osts": NUMBER,
        "nics": array(TEXT),
        "nvme_mib": array(POSITIVE),
        "mgt_disk": BOOL,
        "failover_for": NAME,
        "count": POSITIVE,
    },
    "id roles",
)
FSTYPE = choices("ldiskfs", "zfs", "wbcfs")
FILESYSTEM = obj(
    {
        "initial": choices("fresh"),
        "configured": BOOL,
        "mounted": BOOL,
        "backend": FSTYPE,
        "backends": obj(dict.fromkeys(("mdt", "ost", "mgt"), FSTYPE)),
        "ost_count": NUMBER,
        "mdt_placement": choices(*MDT_PLACEMENTS),
        "ip_family": choices("ipv4", "ipv6"),
        "real_nids": BOOL,
    },
    "initial configured mounted backend",
)
REPRODUCER = obj(
    {
        "instructions": string(r"[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+"),
        "files": array(
            obj(
                {
                    "name": string(r"[a-zA-Z0-9_][a-zA-Z0-9_.+ ~-]{0,254}"),
                    "base64": string(r"[A-Za-z0-9+/]*={0,2}"),
                },
                "name base64",
            )
        ),
    }
)
SETUP = obj(
    {
        "schema": choices(SCHEMA),
        "exporter": obj({"ltvm": TEXT, "qemu": TEXT}, "ltvm qemu"),
        "kind": choices("vm", "cluster"),
        "builds": {
            "type": "object",
            "propertyNames": NAME,
            "additionalProperties": BUILD,
        },
        "defaults": DEFAULTS,
        "nodes": array(NODE),
        "filesystem": FILESYSTEM,
        "reproducer": REPRODUCER,
    },
    "schema kind builds defaults nodes filesystem",
)
SETUP["$schema"] = "https://json-schema.org/draft/2020-12/schema"


def _check(value: Any, spec: Record, path: str) -> None:
    # Keep the runtime dependency-free. These are the keywords used above.
    types = {
        "object": dict,
        "array": list,
        "integer": int,
        "boolean": bool,
        "string": str,
    }
    kind = spec["type"]
    actual = type(value)
    if actual is not types[kind]:
        raise ValueError(f"{path}: expected {kind}")
    if kind == "object":
        for key in spec.get("required", []):
            if key not in value:
                raise ValueError(f"{path}: missing {key}")
        for key, item in value.items():
            if "propertyNames" in spec:
                _check(key, spec["propertyNames"], path)
            sub = spec.get("properties", {}).get(
                key, spec["additionalProperties"]
            )
            if not sub:
                raise ValueError(f"{path}: unknown field {key!r}")
            _check(item, sub, f"{path}.{key}")
    elif kind == "array":
        for i, item in enumerate(value):
            _check(item, spec["items"], f"{path}[{i}]")
    elif "enum" in spec and value not in spec["enum"]:
        raise ValueError(f"{path}: expected one of {spec['enum']}")
    elif "minimum" in spec and value < spec["minimum"]:
        raise ValueError(f"{path}: must be at least {spec['minimum']}")
    elif "pattern" in spec and not re.fullmatch(spec["pattern"], value):
        raise ValueError(f"{path}: invalid value")


def portable_nic(raw: str) -> str:
    nic = NicSpec.parse(raw)
    if nic.bdf or nic.socket or nic.lan:
        raise ValueError(
            "host NICs and external sockets require local configuration"
        )
    return str(nic)


def validate(doc: Record) -> list[Record]:
    """Check the manifest and return the ordered, expanded node list."""
    _check(doc, SETUP, "setup")
    if "reproducer" in doc:
        from .setup_reproducer import decode

        decode(doc["reproducer"])
    single = doc["kind"] == "vm"
    fs = doc["filesystem"]
    defaults = doc["defaults"]
    if "p2pmem" in defaults:
        p2pmem.parse(defaults["p2pmem"])
    if fs["mounted"] and not fs["configured"]:
        raise ValueError("a mounted filesystem must be configured")
    if defaults.get("nesting") and defaults.get("disable_nesting"):
        raise ValueError("conflicting nesting settings")
    builds = doc["builds"]
    if defaults["build"] not in builds:
        raise ValueError("unknown default build")
    for key, b in builds.items():
        lustre = b["lustre"]
        source = lustre.get("source")
        if lustre["kind"] == "build":
            if not source:
                raise ValueError(f"{key}: missing Lustre source")
            if source["kind"] == "git":
                if not source.get("repo") or not source.get("commit"):
                    raise ValueError(f"{key}: git source needs repo and commit")
                if "file" in source:
                    raise ValueError(
                        f"{key}: git source cannot require an attachment"
                    )
            elif set(source) - {
                "kind",
                "file",
                "tree_sha256",
            } or not source.get("file"):
                raise ValueError(
                    f"{key}: expected a source attachment filename"
                )
            if "snapshot_sha256" in lustre:
                raise ValueError("a build cannot specify a bundled snapshot")
        elif lustre["kind"] == "bundled":
            if set(lustre) != {"kind", "snapshot_sha256"}:
                raise ValueError("expected a bundled snapshot digest")
        elif set(lustre) != {"kind"}:
            raise ValueError(
                f"{key}: unexpected build settings for {lustre['kind']}"
            )
        if not single and lustre["kind"] == "bundled":
            raise ValueError("bundled deploy is only supported for single VMs")
    nodes: list[Record] = []
    for n in doc["nodes"]:
        count = n.get("count", 1)
        if count + len(nodes) > MAX_NODES:
            raise ValueError(f"at most {MAX_NODES} nodes per setup")
        if "count" in n and (single or n["roles"] != ["client"]):
            raise ValueError("only a cluster client can have count")
        for i in range(count):
            node = {"build": defaults["build"], "mdts": 0, "osts": 0, **n}
            if "count" in n:
                node["id"] += str(i + 1)
            nodes.append(node)
    by_id = {n["id"]: n for n in nodes}
    if not nodes or len(nodes) != len(by_id) or (single and len(nodes) != 1):
        raise ValueError(
            "expected unique node ids and exactly one node for a VM"
        )
    for n in nodes:
        name = n["id"]
        if n["build"] not in builds:
            raise ValueError(f"{name}: unknown build {n['build']}")
        for nic in n.get("nics", []):
            portable_nic(nic)
        roles = set(n["roles"])
        if len(roles) != len(n["roles"]) or bool(roles) == single:
            raise ValueError(f"{name}: give roles only to cluster nodes")
        if single:
            if n.get("mgt_disk") or n.get("failover_for"):
                raise ValueError(
                    "a standalone VM cannot be a failover pair or a separate MGT"
                )
            continue
        if ("mds" in roles) != bool(n["mdts"]) or ("oss" in roles) != bool(
            n["osts"]
        ):
            raise ValueError(f"{name}: roles and target counts disagree")
        if n.get("mgt_disk") and not {"mds", "mgs"} <= roles:
            raise ValueError("mgt_disk needs a combined MGS and MDS")
        if "failover" in roles or "failover_for" in n:
            primary = by_id.get(n.get("failover_for", ""))
            if (
                roles != {"failover"}
                or not primary
                or not (set(primary["roles"]) & {"mds", "oss", "mgs"})
            ):
                raise ValueError(f"{name}: invalid failover partner")
            if any(
                n.get(k) != primary.get(k)
                for k in ("build", "nics", "nvme_mib")
            ):
                raise ValueError(f"{name}: partner must match its primary")
    partners = [n["failover_for"] for n in nodes if "failover_for" in n]
    if len(set(partners)) != len(partners):
        raise ValueError("a primary may have only one failover partner")
    used = {n["build"] for n in nodes}
    if used != set(builds):
        raise ValueError("unused build in setup")
    if len({b["arch"] for b in builds.values()}) != 1:
        raise ValueError("mixed architectures need a multi-host cluster")
    if not fs["configured"] and any(
        b["lustre"]["kind"] != "image" for b in builds.values()
    ):
        raise ValueError("an unconfigured setup cannot request a deployment")
    if single and any(
        fs.get(k) for k in ("backends", "ip_family", "mdt_placement")
    ):
        raise ValueError("cluster filesystem options on a VM")
    if all(b["lustre"]["kind"] == "image" for b in builds.values()):
        if fs["backend"] != "ldiskfs" or fs.get("backends"):
            raise ValueError("image Lustre requires ldiskfs")
        if single and fs.get("ost_count"):
            raise ValueError("image VM cannot override OST count")
    return nodes
