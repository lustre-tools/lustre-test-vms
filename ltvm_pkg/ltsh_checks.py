"""Evaluate ltsh.sh requirements against the facts available to the planner."""

from __future__ import annotations

import operator
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from .ltsh_header import Header

OPS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">=": operator.ge,
    ">": operator.gt,
}
_OP = r"(<=|>=|==|!=|<|>)"
COUNT = re.compile(rf"{_OP}?[ \t]*([0-9]+)")
PAGE = re.compile(rf"{_OP}?[ \t]*([0-9]+)(K?)", re.I)
_FREE = re.compile(r"(?:(<=|>=|<|>)[ \t]*)?([0-9].*)")
SIZE = re.compile(r"[0-9]+(?:[KMGT](?:I?B)?)?", re.I)
_VERSION = re.compile(
    r"v?([0-9]+)[._]([0-9]+)(?:[._]([0-9]+))?(?:[._]([0-9]+))?"
    r"(?:-([0-9]+)-g[0-9a-f]+)?"
)

COUNTS = {
    "mdtcount": "mdts",
    "ostcount": "osts",
    "clientcount": "clients",
    "mdsnodes": "mds",
    "ossnodes": "oss",
}
VERSIONS = {
    "mds1_version",
    "ost1_version",
    "mgs_version",
    "client_version",
    "linux_version",
}
FSTYPES = {"fstype", "mds1_fstype", "ost1_fstype"}
PAGES = {"pagesize", "mds1_pagesize", "ost1_pagesize"}
SIZES = {"target_size", "mdt_size", "ost_size"}
FREE = {
    f"{facet}free_{unit}"
    for facet in ("", "mdt_", "ost_")
    for unit in ("space", "inodes")
}
PENDING = {"nettype", "security", "mgs"}
REMOTE = {"remote_client", "remote_mds", "remote_ost"}
REQUIRES = {
    *COUNTS,
    *VERSIONS,
    *FSTYPES,
    *PAGES,
    *SIZES,
    *FREE,
    *PENDING,
    *REMOTE,
    "remote_nodes",
    "failover",
    "ipv6",
    "memory",
    "nics",
    "devices",
    "tools",
    "reason",
}


def number(value: str, *, inodes: bool = False) -> int:
    """ltsh_number returns KiB for space and units for inodes."""
    match = re.fullmatch(r"([0-9]+)([KMGT]?)I?B?", value, re.I)
    if not match:
        raise ValueError(f"bad size {value!r}")
    suffix = match[2].upper()
    shift = 10 * "KMGT".find(suffix) + 10 if suffix else 0
    if not inodes:
        shift = max(0, shift - 10)
    # Bash does signed 64-bit arithmetic, including its shift here.
    return ((int(match[1]) << shift) + (1 << 63)) % (1 << 64) - (1 << 63)


def free_bound(key: str, value: str) -> tuple[str, int]:
    """The comparison and the KiB or inodes of a free space field."""
    match = _FREE.fullmatch(value)
    if not match:
        raise ValueError(f"bad requires.{key} {value!r}")
    return match[1] or ">=", number(match[2], inodes=key.endswith("inodes"))


def version_code(value: str) -> int:
    """What test-framework.sh packs into four unsigned bytes."""
    fields = re.findall(r"[0-9]+", value)[:4]
    code = 0
    for item in fields + ["0"] * (4 - len(fields)):
        code = (code << 8) | min(255, int(item))
    return code


def version_bound(value: str) -> tuple[str, int]:
    bound = re.fullmatch(rf"{_OP}[ \t]*([A-Za-z0-9].*)", value)
    op, version = (bound[1], bound[2]) if bound else (">=", value)
    m = _VERSION.fullmatch(version)
    if not m:
        raise ValueError(f"bad version {value!r}")
    dotted = ".".join((m[1], m[2], m[3] or "0", m[5] or m[4] or "0"))
    return op, version_code(dotted)


def require_value(key: str, value: str) -> object:
    """Decode one value using the same grammar as the framework."""
    if key in COUNTS or key in {"nics", "remote_nodes"}:
        match = COUNT.fullmatch(value)
        if match and (key != "nics" or value == value.lstrip()):
            return match[1] or ">=", int(match[2])
    elif key in PAGES:
        match = PAGE.fullmatch(value)
        if match:
            return match[1] or ">=", int(match[2]) * (1024 if match[3] else 1)
    elif key in VERSIONS:
        return version_bound(value)
    elif key in FREE:
        return free_bound(key, value)
    elif key in SIZES or key == "memory":
        if SIZE.fullmatch(value):
            return number(value)
    elif (key in REMOTE or key == "ipv6") and value in {"true", "false"}:
        return value == "true"
    elif key == "failover" and set(value.split()) <= {"mds", "ost"}:
        return value.split()
    elif key in FSTYPES or key in {"tools", "nettype"}:
        return value.split()
    elif key == "devices" and set(value.split()) <= {"t10pi", "fs2"}:
        return value.split()
    elif key == "security" and set(value.split()) <= {
        "gss",
        "krb5",
        "ssk",
        "none",
    }:
        return value.split()
    elif key == "mgs" and value in {"separate", "combined"}:
        return value
    elif key == "reason":
        return value
    elif key not in REQUIRES:
        raise ValueError(f"unknown requires.{key}")
    raise ValueError(f"bad requires.{key} {value!r}")


def requirements(header: Header) -> dict[str, object]:
    return {
        key: require_value(
            key, value if key in FREE else value.replace("\n", " ")
        )
        for path, value in header.values.items()
        if path.startswith("requires.")
        for key in [path[9:]]
    }


@dataclass
class Machine:
    counts: Mapping[str, int] = field(default_factory=dict)
    values: Mapping[str, int] = field(default_factory=dict)
    fstypes: Mapping[str, str] = field(default_factory=dict)
    tools: Collection[str] | None = None
    remote: bool = False
    failover: Collection[str] = ()
    ipv6: bool = False
    pi: bool = False
    block_mdt: bool = True
    fs2: bool = False
    clientonly: bool = False


@dataclass(frozen=True)
class Finding:
    field: str
    status: str
    reason: str


def _bound(need: object, have: int | None) -> bool | None:
    assert isinstance(need, tuple)
    return None if have is None else OPS[need[0]](have, need[1])


def _minimum(need: object, have: int | None) -> bool | None:
    assert isinstance(need, int)
    return None if have is None else have >= need


def _holds(key: str, need: object, machine: Machine) -> bool | None:
    if key in COUNTS:
        return _bound(need, machine.counts.get(COUNTS[key], 1))
    if key in PAGES:
        if machine.clientonly and key != "pagesize":
            return False
        return _bound(need, machine.values.get(key))
    if key in VERSIONS or key in {"nics", "remote_nodes"}:
        return _bound(need, machine.values.get(key))
    if key in FREE:
        return _bound(need, machine.values.get(key))
    if key in SIZES or key == "memory":
        return _minimum(need, machine.values.get(key))
    if key in REMOTE:
        return not need or machine.remote
    if key == "ipv6":
        return not need or machine.ipv6
    assert isinstance(need, list)
    if key == "failover":
        return set(need) <= set(machine.failover)
    if key == "tools":
        return (
            set(need) <= set(machine.tools)
            if machine.tools is not None
            else None
            if need
            else True
        )
    if key == "devices":
        return (
            "t10pi" not in need
            or machine.pi
            and machine.fstypes.get("ost1") == "ldiskfs"
        ) and ("fs2" not in need or machine.fs2 or not machine.block_mdt)
    facets = (
        ("mds1", "ost1") if key == "fstype" else (key.removesuffix("_fstype"),)
    )
    if any(facet not in machine.fstypes for facet in facets):
        return None
    return all(machine.fstypes[facet] in need for facet in facets)


def evaluate(
    header: Header,
    machine: Machine,
    *,
    parallel: bool = False,
    actual: bool = False,
) -> list[Finding]:
    """Static checks and the start-time checks for which facts are known."""
    if header.errors:
        return [Finding("header", "error", reason) for reason in header.errors]
    if ticket := header.values.get("always_except"):
        return [Finding("always_except", "skip", ticket)]
    if parallel and not header.parallel:
        return [
            Finding(
                "PARALLEL", "skip", "shared state is changed, read or unknown"
            )
        ]
    try:
        req = requirements(header)
    except ValueError as exc:
        return [Finding("requires", "error", str(exc))]
    findings = []
    for key, need in req.items():
        if key == "reason":
            continue
        raw = header.values[f"requires.{key}"]
        if key in PENDING:
            findings.append(
                Finding(key, "pending", "handled elsewhere, pending")
            )
            continue
        if key in FREE and header.start != "mounted":
            findings.append(
                Finding(
                    key, "error", f"{key} needs the client mounted at start"
                )
            )
            continue
        holds = _holds(key, need, machine)
        if holds is False and key == "tools" and not actual:
            holds = None
        if holds is False:
            status = "skip_env" if key == "tools" else "skip"
            why = header.values.get("requires.reason")
            available = (
                machine.values.get(key)
                if key not in COUNTS
                else machine.counts.get(COUNTS[key])
            )
            detail = (
                f" (has {available})"
                if available is not None and key not in VERSIONS
                else ""
            )
            if key == "tools" and machine.tools is not None:
                assert isinstance(need, list)
                detail = f" ({', '.join(t for t in need if t not in machine.tools)} not installed)"
            findings.append(
                Finding(
                    key,
                    status,
                    f"needs {key} {raw}{detail}"
                    + (f" for {why}" if why else ""),
                )
            )
        elif holds is None:
            findings.append(
                Finding(key, "unknown", f"check {key} {raw} in the guest")
            )
        else:
            findings.append(Finding(key, "met", f"{key} {raw}"))
    return findings
