"""Read .ltsh requirements and fit them to the queue's machine shapes."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import nvme_pi, suite_plan
from . import suite_shape as shape

log = logging.getLogger(__name__)

_COUNT = re.compile(r"(?:(<=|>=|==|!=|<|>)\s*)?([0-9]+)")
_SIZE = re.compile(r"([0-9]+)(?:([KMGT])(?:I?B)?)?", re.I)
_COUNTS = {
    "mdtcount": "mdts",
    "ostcount": "osts",
    "mdsnodes": "mds",
    "ossnodes": "oss",
    "clientcount": "clients",
}
_SIZE_KEYS = ("target_size", "mdt_size", "ost_size")
_COUNT_HEADERS = {setting: key for key, setting in _COUNTS.items()}
_SETTING_HEADERS = {
    **_COUNT_HEADERS,
    "mem": "memory",
    "disk": "target_size",
    "nics": "nics",
    "mgs": "mgs",
    "ost_pi": "devices",
    shape.RDMA: "nettype",
    "ssk": "security",
}
SSK_ITEM = (shape.CLUSTER, "=", shape.SSK_SPEC.partition(":")[2])
_FSTYPES = ("fstype", "mds1_fstype", "ost1_fstype")
# What Lustre calls the PI devices, and what it called them before
# change 73133.
_PI = ("t10pi", "pi")
_PLACEMENT_FIELDS = {
    *_COUNTS,
    *_SIZE_KEYS,
    "remote_client",
    "memory",
    "nics",
    "devices",
    "mgs",
    "nettype",
    "security",
    *_FSTYPES,
}


@dataclass(frozen=True)
class Count:
    op: str
    value: int

    @classmethod
    def parse(cls, key: str, value: object) -> Count:
        m = _COUNT.fullmatch(str(value))
        if not m:
            raise ValueError(f"bad {key}: {value!r}")
        op, count = m[1] or ">=", int(m[2])
        if op == ">":
            return cls(">=", count + 1)
        if op == "<":
            return cls("<=", count - 1)
        return cls(op, count)

    def fit(self, have: int, minimum: int = 1, unit: int = 1) -> int | None:
        """Choose the nearest per-host count with `unit` hosts in total."""
        low = minimum
        high = None
        if self.op in (">=", "=="):
            low = max(low, -(-self.value // unit))
        if self.op in ("<=", "=="):
            high = self.value // unit
            if high < low:
                return None
        want = max(have, low)
        if high is not None:
            want = min(want, high)
        if self.op == "!=" and want * unit == self.value:
            want = want - 1 if want > low else want + 1
        return want


@dataclass
class Needs:
    counts: dict[str, Count] = field(default_factory=dict)
    remote: bool = False
    memory: int = 0
    nics: Count | None = None
    devices: list[str] = field(default_factory=list)
    sizes: dict[str, int] = field(default_factory=dict)
    mgs: str = ""
    fstype: list[str] = field(default_factory=list)
    nettype: list[str] = field(default_factory=list)
    fills: list[str] = field(default_factory=list)
    slow: bool = False
    security: list[str] = field(default_factory=list)
    # The header's approximate run time, 0 when it gives none.
    duration: float = 0.0
    fields: frozenset[str] = frozenset()

    @property
    def wants_rdma(self) -> bool:
        """Does it need o2ib, where the queue's machines have tcp?"""
        return "o2ib" in self.nettype and "tcp" not in self.nettype

    @property
    def ssk(self) -> bool:
        """Shared keys, which are also the GSS that needs no KDC."""
        return bool({"ssk", "gss"}.intersection(self.security))

    @property
    def vm_memory(self) -> int:
        """The VM RAM needed for this MemTotal, including guest reserves."""
        return self.memory + 128 + shape.kdump_mem() if self.memory else 0


def _size(key: str, value: object, bare: str) -> int:
    m = _SIZE.fullmatch(str(value))
    if not m:
        raise ValueError(f"bad {key}: {value!r}")
    return int(m[1]) << (10 * " KMGT".index((m[2] or bare).upper()))


def _list(key: str, value: object) -> list[str]:
    if isinstance(value, str):
        return value.split()
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise ValueError(f"bad {key}: {value!r}")


def _fstypes(req: dict[str, Any]) -> list[str]:
    """The backends every fstype field allows: a machine has one."""
    lists = [_list(key, req[key]) for key in _FSTYPES if key in req]
    if not lists:
        return []
    out = [fs for fs in lists[0] if all(fs in other for other in lists)]
    if not out:
        raise ValueError("mds1_fstype and ost1_fstype have none in common")
    return out


def _mapping(key: str, value: object) -> dict[str, Any]:
    if value == "":
        return {}
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return dict(value)
    raise ValueError(f"bad {key}: expected a mapping")


def _needs(defaults: dict[str, Any], own: dict[str, Any]) -> Needs:
    req = _mapping("requires", defaults.get("requires", ""))
    req.update(_mapping("requires", own.get("requires", "")))
    out = Needs(
        counts={
            dst: Count.parse(key, req[key])
            for key, dst in _COUNTS.items()
            if key in req
        },
        devices=_list("devices", req.get("devices", [])),
        fstype=_fstypes(req),
        nettype=_list("nettype", req.get("nettype", [])),
        slow=own.get("slow", defaults.get("slow")) in ("true", "yes"),
        fills=_list("fills", own.get("fills", defaults.get("fills", []))),
        security=_list("security", req.get("security", [])),
        fields=frozenset(_PLACEMENT_FIELDS.intersection(req)),
    )
    out.devices = ["pi" if d in _PI else d for d in out.devices]
    duration = str(own.get("duration", defaults.get("duration", "")))
    if duration.isdigit():
        out.duration = float(duration)
    if "remote_client" in req:
        if req["remote_client"] not in ("true", "false"):
            raise ValueError("remote_client expects true or false")
        out.remote = req["remote_client"] == "true"
    if "memory" in req:
        out.memory = -(-_size("memory", req["memory"], "M") // (1 << 20))
    if "nics" in req:
        out.nics = Count.parse("nics", req["nics"])
    for key in _SIZE_KEYS:
        if key in req:
            out.sizes[key] = _size(key, req[key], "K")
    if "mgs" in req:
        if req["mgs"] not in ("combined", "separate"):
            raise ValueError("mgs expects combined or separate")
        out.mgs = req["mgs"]
    for key, values, allowed in (
        ("devices", out.devices, {"pi", "fs2"}),
        ("fills", out.fills, {"mdt", "ost"}),
        ("security", out.security, {"gss", "krb5", "ssk", "none"}),
    ):
        if set(values) - allowed:
            raise ValueError(f"bad {key}: {values!r}")
    return out


def _read_file(path: Path, lines: list[str]) -> dict[str, Needs]:
    defaults: dict[str, Any] | Exception = {}
    own: dict[str, Any] | Exception = {}
    document: list[str] | None = None
    docs = 0
    out: dict[str, Needs] = {}
    for line in [*lines, ""]:
        comment = line[1:].removeprefix(" ").rstrip()
        if not line.startswith("#") or comment == "...":
            if document is not None:
                try:
                    data: dict[str, Any] | Exception = _mapping(
                        "header",
                        yaml.load("\n".join(document), Loader=yaml.BaseLoader)
                        or {},
                    )
                except (ValueError, yaml.YAMLError) as e:
                    data = e
                if docs == 1:
                    defaults = data
                else:
                    own = data
                document = None
        elif comment == "---":
            docs += 1
            document = []
        elif document is not None:
            document.append(comment)
        if m := suite_plan._LTSH_FUNC.match(line):
            test = m[1]
            try:
                if isinstance(defaults, Exception):
                    raise defaults
                if isinstance(own, Exception):
                    raise own
                inline = _mapping("subtests", defaults.get("subtests", ""))
                entry = inline.get(test, "")
                # A scalar subtest entry is shorthand for its summary.
                local = {} if isinstance(entry, str) else _mapping(test, entry)
                out[test] = _needs(defaults, own or local)
            except (ValueError, yaml.YAMLError) as e:
                log.warning(
                    "%s: test_%s: cannot read .ltsh requirements: %s",
                    path,
                    test,
                    e,
                )
            own = {}
        elif line.strip() and not line.startswith("#"):
            own = {}
    return out


def read(tree: Path, suite: str) -> dict[str, Needs]:
    """Read defaults and overrides from the tree selected for the run."""
    out: dict[str, Needs] = {}
    for path in sorted(
        (tree / "lustre" / "tests" / f"{suite}.d").glob("*.ltsh")
    ):
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError as e:
            log.warning("%s: cannot read .ltsh requirements: %s", path, e)
            continue
        for test, needs in _read_file(path, lines).items():
            out.setdefault(test, needs)
    return out


def durations(tree: Path, suite: str) -> dict[str, float]:
    """The run times in the headers of *suite*, by subtest."""
    return {t: n.duration for t, n in read(tree, suite).items() if n.duration}


def wants_zfs(suite: str, test: str, needs: Needs | None) -> bool:
    """Does the subtest run only on ZFS targets?"""
    if needs and needs.fstype:
        return "ldiskfs" not in needs.fstype
    need = shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
    return any(key == shape.ZFS for key, _, _ in shape.parse_need(need))


def wants_rdma(suite: str, test: str, needs: Needs | None) -> bool:
    """Does the subtest run only on an o2ib network?"""
    if needs and "nettype" in needs.fields:
        return needs.wants_rdma
    need = shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
    return any(key == shape.RDMA for key, _, _ in shape.parse_need(need))


def wants_ssk(suite: str, test: str, needs: Needs | None) -> bool:
    """Does the subtest run only with shared keys, or GSS of any kind?"""
    if needs and "security" in needs.fields:
        return needs.ssk
    need = shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
    return any(item == SSK_ITEM for item in shape.parse_need(need))


def _disk_fields(needs: Needs) -> tuple[str, ...]:
    """The stated fields that jointly replace a uniform disk bound."""
    if "target_size" in needs.fields:
        return ("target_size",)
    if {"mdt_size", "ost_size"} <= needs.fields:
        return ("mdt_size", "ost_size")
    return ()


def _cluster_settings(value: str) -> dict[str, str]:
    return dict(item.split("=", 1) for item in value.split(",") if item)


def _placement_fields(key: str, needs: Needs) -> tuple[str, ...]:
    if key == "disk":
        return _disk_fields(needs)
    if key == shape.ZFS:
        return tuple(f for f in _FSTYPES if f in needs.fields)
    field = _SETTING_HEADERS.get(key, "")
    return (field,) if field in needs.fields else ()


def legacy_items(
    suite: str, test: str, needs: Needs
) -> list[tuple[str, str, str]]:
    """Keep the per-subtest bounds for fields left to the table."""
    out = []
    for key, op, value in shape.parse_need(
        shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
    ):
        if key == shape.CLUSTER:
            if (
                value == shape.REMOTE_SPEC.partition(":")[2]
                and "remote_client" in needs.fields
            ):
                continue
            if (key, op, value) == SSK_ITEM and "security" in needs.fields:
                continue
            settings = _cluster_settings(value)
            remaining = [
                f"{k}={v}"
                for k, v in settings.items()
                if not _placement_fields(k, needs)
            ]
            if remaining or not settings:
                out.append((key, op, ",".join(remaining)))
        elif not _placement_fields(key, needs):
            out.append((key, op, value))
    return out


def _bound_difference(
    key: str, op: str, value: str, needs: Needs, *, cluster: bool = False
) -> str | None:
    fields = _placement_fields(key, needs)
    if not fields:
        return None
    if key == shape.ZFS:
        differs = needs.fstype != ["zfs"]
    elif key == shape.RDMA:
        differs = not needs.wants_rdma
    elif key == "disk":
        differs = op != ">=" or max(needs.sizes.values()) != shape._disk_bytes(
            value
        )
    elif key == "mem":
        memory = int(value) + (0 if cluster else shape.kdump_mem())
        differs = op != ">=" or needs.vm_memory != memory
        value = f"{memory} MiB"
    elif key in _COUNT_HEADERS:
        differs = needs.counts[key] != Count(op, int(value))
    elif key == "nics":
        differs = needs.nics != Count(op, int(value))
    elif key == "mgs":
        differs = needs.mgs != value and not (
            value == "oss" and needs.mgs == "separate"
        )
    elif key == "ssk":
        differs = not needs.ssk
    else:  # ost_pi
        differs = bool(value) != ("pi" in needs.devices)
    if differs:
        return f"{'/'.join(fields)} (subtest {op} {value})"
    return None


def differences(suite: str, test: str, needs: Needs) -> list[str]:
    """Report each conflicting suite or subtest value for stated fields."""
    out = []
    legacy = shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
    for key, op, value in shape.parse_need(legacy):
        if key == shape.CLUSTER:
            if (
                value == shape.REMOTE_SPEC.partition(":")[2]
                and "remote_client" in needs.fields
                and not needs.remote
            ):
                out.append("remote_client (subtest true)")
            for setting, bound in _cluster_settings(value).items():
                op = (
                    ">="
                    if setting in _COUNT_HEADERS
                    or setting in ("nics", "mem", "disk")
                    else "="
                )
                if note := _bound_difference(
                    setting, op, bound, needs, cluster=True
                ):
                    out.append(note)
        elif note := _bound_difference(key, op, value, needs):
            out.append(note)
    if (
        "devices" in needs.fields
        and test in shape.PI_SUBTESTS.get(suite, ())
        and "pi" not in needs.devices
    ):
        out.append("devices (subtest [pi])")
    osts = shape.SUITE_OSTS.get(suite)
    if osts is not None and "osts" in needs.counts:
        if needs.counts["osts"] != Count(">=", osts):
            out.append(f"ostcount (suite >= {osts})")
    if (
        mem := shape.SUITE_MEM.get(suite)
    ) is not None and "memory" in needs.fields:
        vm_memory = mem + shape.kdump_mem()
        if needs.vm_memory != vm_memory:
            out.append(f"memory (suite >= {vm_memory} MiB)")
    return list(dict.fromkeys(out))


def _fit_count(
    spec: dict[str, Any], needs: Needs, disks: str, hosts: str, minimum: int
) -> None:
    host_need = needs.counts.get(hosts, Count(">=", 1))
    disk_need = needs.counts.get(disks, Count(">=", 1))
    current = int(spec[hosts])
    fitted = host_need.fit(current)
    if fitted is None:
        raise shape.ShapeError(f"cannot satisfy {hosts} count")
    # A cluster allocates an equal number of targets to each host.
    have = int(spec[disks])
    for candidate in (fitted, host_need.fit(1), host_need.fit(disk_need.value)):
        if candidate is None:
            continue
        per_host = max(1, -(-minimum // candidate))
        count = disk_need.fit(have, minimum=per_host, unit=candidate)
        if count is not None:
            spec[hosts], spec[disks] = candidate, count
            return
    raise shape.ShapeError(f"cannot satisfy {hosts} and {disks} counts")


# The most a header can ask ltvm for.  Lustre's own header tests ask for
# 1000 servers or a petabyte to see the framework skip them.
_CEILINGS = {
    "mds": 8,
    "oss": 8,
    "clients": 8,
    "mdts": 16,
    "osts": 32,
    "nics": 8,
    "mem": 16 << 10,
}
_DISK_CEILING = 64 << 30


def _check_ceilings(want: dict[str, Any], base: dict[str, Any]) -> None:
    for key, most in _CEILINGS.items():
        if int(want.get(key) or 0) > max(most, int(base.get(key) or 0)):
            raise shape.ShapeError(f"{key}={want[key]} is over {most}")
    if shape._disk_bytes(want["disk"]) > max(
        _DISK_CEILING, shape._disk_bytes(base["disk"])
    ):
        raise shape.ShapeError(f"disk={want['disk']} is over 64G")


def fit(
    suite: str,
    name: str,
    needs: Needs,
    cfg: dict[str, Any],
    *,
    suite_memory: int = 0,
) -> str | None:
    """Fit the header's constraints after applying the surviving table values."""
    shapes = cfg["shapes"]
    base = shapes[name]
    want = dict(base)
    ost_floor = (
        shape.SUITE_OSTS.get(suite, 0) if "osts" not in needs.counts else 0
    )
    if "krb5" in needs.security:
        raise shape.ShapeError("krb5 needs a cluster with a KDC")
    need_cluster = (
        needs.remote
        or needs.ssk
        or any(
            node_count != 1
            for key in ("mds", "oss", "clients")
            if (node_count := needs.counts.get(key, Count(">=", 1)).fit(1))
            is not None
        )
    )
    if need_cluster and want["kind"] == shape.SINGLE:
        want = shape.parse(
            shape.SSK_SPEC if needs.ssk else shape.REMOTE_SPEC, cfg
        )
        for key in (
            "mdts",
            "osts",
            "vcpus",
            "mem",
            "nics",
            "slow",
            "selinux",
            "target",
            "ost_pi",
            shape.ZFS,
            shape.RDMA,
        ):
            want[key] = base.get(key, 0)
        if base["disk"]:
            want["disk"] = base["disk"]
        if base["mgs"]:
            want["mgs"] = "separate"
    if want["kind"] == shape.CLUSTER:
        for disks, hosts in (("mdts", "mds"), ("osts", "oss")):
            _fit_count(
                want, needs, disks, hosts, ost_floor if disks == "osts" else 1
            )
        clients = needs.counts.get("clients", Count(">=", 1)).fit(
            want["clients"]
        )
        if clients is None:
            raise shape.ShapeError("cannot satisfy client count")
        want["clients"] = clients
        if want["mds"] > 1 or want["oss"] > 1:
            want["servers"] = "separate"
        if needs.ssk:
            want["ssk"] = 1
    else:
        want["osts"] = max(want["osts"], ost_floor)
        for key, count in needs.counts.items():
            current = want.get(key, 1)
            fitted = count.fit(
                current, minimum=ost_floor if key == "osts" else 1
            )
            if fitted is None:
                raise shape.ShapeError(f"cannot satisfy {key} count")
            if key in want:
                want[key] = fitted
    if needs.mgs and (needs.mgs != "separate" or want["mgs"] != "oss"):
        want["mgs"] = (
            int(needs.mgs == "separate")
            if want["kind"] == shape.SINGLE
            else needs.mgs
        )
    if (
        needs.fstype
        and "ldiskfs" not in needs.fstype
        and not shape.on_zfs(cfg, want)
    ):
        shape.set_zfs(want)
    if needs.wants_rdma:
        want[shape.RDMA] = 1
    if suite_memory:
        want["mem"] = max(want["mem"], suite_memory)
    if needs.memory:
        want["mem"] = max(want["mem"], needs.vm_memory)
    if needs.nics is not None:
        nics = needs.nics.fit(want["nics"])
        if nics is None:
            raise shape.ShapeError("cannot satisfy NIC count")
        want["nics"] = nics
    if needs.sizes:
        size = max(needs.sizes.values())
        if shape._disk_bytes(want["disk"]) < size:
            want["disk"] = f"{-(-size // (1 << 20))}M"
    if "fs2" in needs.devices:
        if want["kind"] != shape.SINGLE or want["ost_pi"]:
            raise shape.ShapeError("fs2 devices require a single VM without PI")
        want["fs2"] = 1
    if "pi" in needs.devices:
        if want.get("fs2") or want.get("failover") or cfg.get("timewarp"):
            raise shape.ShapeError(
                "PI devices exclude fs2, failover and timewarp"
            )
        if shape.on_zfs(cfg, want):
            raise shape.ShapeError("PI devices require ldiskfs")
        want["ost_pi"] = want["ost_pi"] or (
            "mixed" if want["osts"] >= 2 else "512"
        )
    if mode := want["ost_pi"]:
        if problem := nvme_pi.layout_problem(mode, want["osts"]):
            raise suite_plan.PlanError(f"{suite} shape {name}: {problem}")
    if want == base:
        return None
    _check_ceilings(want, base)
    return shape.register_shape(shapes, f"{name}-ltsh", want)
