"""Job shapes for `ltvm suite queue`: what a job runs on.

A shape is a single VM or a cluster, with its layout.  The queue keeps
its shapes in its config, by name, each resolved to a dict of every
setting, so a --resume makes the same machines:

    single                    one VM, from --vcpus, --mem, --mdt-disks ...
    cluster                   the October layout: an MGS+MDS host with 2
                              MDTs, an OSS host with 4 OSTs, 2 clients;
                              2 vCPU and 2 GB per node, 3 GB disks

`--shape NAME=SPEC` defines another, or redefines one of those two.  A
SPEC is the kind, then settings:

    single:mdts=4,mgs=1       4 MDTs and a separate MGT disk
    cluster:clients=3         a third client
    cluster:mgs=separate,failover=mds

Single settings: vcpus, mem, mdts, osts, mgs (1: a separate MGT, on an
extra disk the job names as MGSDEV), nics (NICs in all; the extra ones
are `--nic tcp`).  Cluster settings: mds, oss, clients (hosts of each),
mdts and osts (disks per MDS or OSS host), vcpus, mem, disk (per node),
mgs (combined: on the first MDS host; oss: on the first OSS host, with
its own disk; separate: a node of its own), failover (mds, oss or
mds+oss: a partner for the first host of each), nics.
"""

from __future__ import annotations

import re
from typing import Any

SINGLE = "single"
CLUSTER = "cluster"
KINDS = (SINGLE, CLUSTER)

CLUSTER_DEFAULT: dict[str, Any] = {
    "mds": 1,
    "oss": 1,
    "clients": 2,
    "mdts": 2,
    "osts": 4,
    "vcpus": 2,
    "mem": 2048,
    "disk": "3G",
    "mgs": "combined",
    "failover": "",
    "nics": 1,
}
# Settings that change what a subtest takes, and so key its timings.
_LAYOUT = {
    SINGLE: ("mdts", "osts", "mgs", "nics"),
    CLUSTER: (
        "mds",
        "oss",
        "clients",
        "mdts",
        "osts",
        "mgs",
        "failover",
        "nics",
    ),
}
_INT = {"vcpus", "mem", "mdts", "osts", "mds", "oss", "clients", "nics"}
_KEYS = {
    SINGLE: {"vcpus", "mem", "mdts", "osts", "mgs", "nics"},
    CLUSTER: set(CLUSTER_DEFAULT),
}
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_SIZE_RE = re.compile(r"^[0-9]+[KMGT]?$")


class ShapeError(ValueError):
    pass


def single_default(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": SINGLE,
        "vcpus": int(cfg.get("vcpus") or 2),
        "mem": int(cfg.get("mem") or 3072),
        "mdts": int(cfg.get("mdt_disks") or 1),
        "osts": int(cfg.get("ost_disks") or 2),
        "mgs": 0,
        "nics": 1,
    }


def cluster_default(cfg: dict[str, Any]) -> dict[str, Any]:
    d = {"kind": CLUSTER, **CLUSTER_DEFAULT}
    if cfg.get("disk_size"):
        d["disk"] = str(cfg["disk_size"])
    return d


def parse(spec: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """A SPEC (`cluster:clients=3`) resolved against the defaults."""
    kind, _, rest = spec.partition(":")
    if kind not in KINDS:
        raise ShapeError(f"shape {spec!r}: want single or cluster first")
    out = single_default(cfg) if kind == SINGLE else cluster_default(cfg)
    for item in [w for w in rest.split(",") if w]:
        k, sep, v = item.partition("=")
        if not sep or k not in _KEYS[kind]:
            raise ShapeError(
                f"shape {spec!r}: {item!r} is not one of "
                f"{', '.join(sorted(_KEYS[kind]))} (as KEY=VALUE)"
            )
        if k in _INT:
            if not v.isdigit():
                raise ShapeError(f"shape {spec!r}: {k} wants a number")
            out[k] = int(v)
        else:
            out[k] = v
    if kind == SINGLE:
        if out["mgs"] not in (0, 1, "0", "1"):
            raise ShapeError(f"shape {spec!r}: mgs is 0 or 1 on a single VM")
        out["mgs"] = int(out["mgs"])
        if out["mdts"] < 1 or out["vcpus"] < 1 or out["nics"] < 1:
            raise ShapeError(f"shape {spec!r}: needs an MDT, a vCPU, a NIC")
        return out
    if out["mgs"] not in ("combined", "oss", "separate"):
        raise ShapeError(f"shape {spec!r}: mgs is combined, oss or separate")
    if out["failover"] not in ("", "mds", "oss", "mds+oss"):
        raise ShapeError(f"shape {spec!r}: failover is mds, oss or mds+oss")
    if not _SIZE_RE.match(str(out["disk"])):
        raise ShapeError(f"shape {spec!r}: disk wants a size like 3G")
    if out["mds"] < 1 or out["oss"] < 1 or out["clients"] < 1:
        raise ShapeError(f"shape {spec!r}: needs an MDS, an OSS, a client")
    if out["mdts"] < 1 or out["osts"] < 1 or out["vcpus"] < 1:
        raise ShapeError(f"shape {spec!r}: needs disks and a vCPU")
    return out


def shapes_from_args(
    defs: list[str], cfg: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """The queue's shapes: single and cluster, then --shape NAME=SPEC."""
    out = {SINGLE: single_default(cfg), CLUSTER: cluster_default(cfg)}
    for d in defs:
        name, sep, spec = d.partition("=")
        if not sep or not _NAME_RE.match(name):
            raise ShapeError(
                f"--shape wants NAME=SPEC (NAME in a-z0-9-), not {d!r}"
            )
        out[name] = parse(spec, cfg)
    return out


def tag(shape: dict[str, Any], cfg: dict[str, Any] | None = None) -> str:
    """What keys a shape's timings: the kind, and the layout settings
    that differ from the kind's default, which for a single VM is the
    queue's own (*cfg*): '' for that VM, whose timings are the ones
    every older store holds."""
    kind = str(shape["kind"])
    base = single_default(cfg or {}) if kind == SINGLE else CLUSTER_DEFAULT
    diff = [
        f"{k}={shape[k]}"
        for k in _LAYOUT[kind]
        if str(shape.get(k)) != str(base.get(k))
    ]
    if kind == SINGLE and not diff:
        return ""
    return kind + (":" + ",".join(diff) if diff else "")


def store_key(fstype: str, shape_tag: str) -> str:
    return f"{fstype}@{shape_tag}" if shape_tag else fstype


def node_specs(name: str, shape: dict[str, Any]) -> list[str]:
    """`ltvm cluster create` node specs for cluster *name*."""
    specs = []
    if shape["mgs"] == "separate":
        specs.append(f"mgs:{name}-mgs")
    for i in range(1, shape["mds"] + 1):
        roles = "mgs+mds" if i == 1 and shape["mgs"] == "combined" else "mds"
        specs.append(f"{roles}:{name}-mds{i}:{shape['mdts']}")
    for i in range(1, shape["oss"] + 1):
        roles = "mgs+oss" if i == 1 and shape["mgs"] == "oss" else "oss"
        specs.append(f"{roles}:{name}-oss{i}:{shape['osts']}")
    for i in range(1, shape["clients"] + 1):
        specs.append(f"client:{name}-c{i}")
    return specs


def failover_pairs(name: str, shape: dict[str, Any]) -> list[str]:
    """`--failover PARTNER=PRIMARY` values."""
    out = []
    for role in [r for r in str(shape.get("failover") or "").split("+") if r]:
        out.append(f"{name}-{role}1f={name}-{role}1")
    return out


def node_names(name: str, shape: dict[str, Any]) -> list[str]:
    """Every VM a cluster of *shape* named *name* is made of."""
    if shape["kind"] == SINGLE:
        return [name]
    nodes = [s.split(":")[1] for s in node_specs(name, shape)]
    return nodes + [p.split("=")[0] for p in failover_pairs(name, shape)]


def size(shape: dict[str, Any]) -> tuple[int, int, int]:
    """(nodes, vCPUs, MB) the shape takes in all."""
    n = len(node_names("x", shape))
    return n, n * int(shape["vcpus"]), n * int(shape["mem"])


def single_env(shape: dict[str, Any]) -> list[str]:
    """What a job on a single VM of *shape* adds to auster's
    environment.  A separate MGT is the last MDT-slot disk, which
    deploy counted as an MDT: the job runs one MDT fewer and names that
    disk as MGSDEV."""
    if shape["kind"] != SINGLE or not shape.get("mgs"):
        return []
    letter = chr(ord("a") + shape["mdts"] + 1)
    return [f"MDSCOUNT={shape['mdts']}", f"MGSDEV=/dev/vd{letter}"]


def describe(shape: dict[str, Any]) -> str:
    n, vcpus, mem = size(shape)
    if shape["kind"] == SINGLE:
        extra = " + MGT" if shape.get("mgs") else ""
        return (
            f"1 VM, {vcpus} vCPU, {mem} MB, {shape['mdts']} MDT{extra}, "
            f"{shape['osts']} OST"
        )
    parts = [
        f"{shape['mds']} MDS x {shape['mdts']} MDT",
        f"{shape['oss']} OSS x {shape['osts']} OST",
        f"{shape['clients']} clients",
    ]
    if shape["mgs"] != "combined":
        parts.append(f"MGS {shape['mgs']}")
    if shape.get("failover"):
        parts.append(f"failover {shape['failover']}")
    return f"{n} VMs ({', '.join(parts)}), {vcpus} vCPU, {mem} MB"
