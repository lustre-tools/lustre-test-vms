"""Host-side facts and placement for the Lustre file headers."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import ltsh_checks as checks
from . import lustre_version, suite_needs, suite_plan
from . import suite_shape as shape
from .image_store import current_image
from .ltsh_header import Header
from .target_config import TargetConfig
from .vm_state import DEFAULT_TARGET

_MIB = 1 << 20
_MAX_DISK = 100 << 30
# Lustre does not format or mount much below this.
_MIN_DISK = 256 << 20
_BIN_DIRS = (
    "bin",
    "sbin",
    "usr/bin",
    "usr/sbin",
    "usr/local/bin",
    "usr/local/sbin",
    "usr/lib64/openmpi/bin",
    "usr/lib64/mpi/gcc/openmpi4/bin",
)


@dataclass
class Guest:
    target: str
    kernel: str
    version: int | None
    page: int | None
    image: Path | None
    config: TargetConfig


@lru_cache(maxsize=64)
def _guest(
    target: str,
    kernel: str | None,
    arch: str | None = None,
    variant: str = "base",
) -> Guest:
    from .cli.util import arch_for

    config = TargetConfig(target, arch=arch_for(target, arch), variant=variant)
    name = config.resolve_kernel(kernel)
    path = config.output_dir / "kernels" / name / "build-tree"
    try:
        release = (path / "include/config/kernel.release").read_text()
    except OSError:
        # Some target labels encode the exact upstream base release;
        # others encode an Ubuntu ABI in place of the upstream patch.
        release = name if config.os_family == "rhel" else ""
        if config.os_family != "rhel" and re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+", name
        ):
            release = name
    km = re.match(r"(\d+\.\d+(?:\.\d+)?)", release)
    version = checks.version_code(km[1]) if km else None
    page: int | None = 4096
    if config.arch == "aarch64":
        try:
            values = (path / ".config").read_text().splitlines()
            page = next(
                (
                    int(m[1]) * 1024
                    for line in values
                    if (
                        m := re.fullmatch(
                            r"CONFIG_ARM64_(4|16|64)K_PAGES=y", line
                        )
                    )
                ),
                None,
            )
        except OSError:
            overrides = config.kernel_config_overrides
            page = next(
                (
                    size * 1024
                    for size in (64, 16, 4)
                    if overrides.get(f"CONFIG_ARM64_{size}K_PAGES") == "y"
                ),
                4096,
            )
    image_dir = config.output_dir / "images" / name
    image = current_image(
        image_dir if variant == "base" else image_dir / variant
    )
    return Guest(target, name, version, page, image, config)


def debugfs() -> str | None:
    """debugfs, which Homebrew keeps off PATH."""
    return shutil.which("debugfs") or shutil.which(
        "/opt/homebrew/opt/e2fsprogs/sbin/debugfs"
    )


@lru_cache(maxsize=16)
def _image_commands(image: Path) -> frozenset[str] | None:
    """Use the ext4 image directory entries, without mounting the image."""
    tool = debugfs()
    if not tool:
        return None
    try:
        result = subprocess.run(
            [tool, "-f", "/dev/stdin", str(image)],
            input="".join(
                f"ls -p /{d}\n"
                for d in (
                    *_BIN_DIRS,
                    "usr/lib/lustre/tests",
                    "usr/lib64/lustre/tests",
                )
            ),
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or not re.search(r"(?m)^/\d+/", result.stdout):
        return None
    return frozenset(
        name
        for mode, name in re.findall(
            r"/\d+/(100[0-7]{3}|120[0-7]{3})/\d+/\d+/([^/\n]+)/",
            result.stdout,
        )
        if int(mode, 8) & 0o111
    )


def _opts(cfg: dict[str, Any], spec: dict[str, Any]) -> dict[str, str]:
    key = (
        "create_opts" if spec["kind"] == shape.SINGLE else "cluster_create_opts"
    )
    words = [word for v in cfg.get(key, ()) for word in shlex.split(v)]
    out = {}
    for i, word in enumerate(words):
        name, _, value = word.partition("=")
        if name in {"--variant", "--kernel", "--arch", "--image"}:
            if not value and i + 1 < len(words):
                value = words[i + 1]
            out[name] = value
    return out


def suite_source(tree: Path, suite: str) -> str:
    for _ in range(2):
        if (tree / "lustre" / "tests" / f"{suite}.d").is_dir():
            break
        inner = suite_plan.wrapped_suite(tree, suite)
        if not inner:
            break
        suite = inner
    return suite


def needs_image(header: Header) -> bool:
    return bool(header.words("requires.tools"))


@dataclass
class Placement:
    name: str
    machine: checks.Machine
    findings: list[checks.Finding]
    target: str
    kernel: str


class Inventory:
    def __init__(self, tree: Path, cfg: dict[str, Any]) -> None:
        self.tree = tree
        self.cfg = cfg
        self._lustre: dict[Path, str | None] = {}

    def lustre(self, tree: Path) -> int | None:
        if tree not in self._lustre:
            self._lustre[tree] = lustre_version.tree_version(tree)
        value = self._lustre[tree]
        if not value:
            return None
        # Pin version writes MAJOR.MINOR.PATCH_COUNT_gHASH. The SHA can
        # contain digits, so only read the tag and commit count.
        m = re.match(r"v?(\d+[._]\d+[._]\d+)(?:[._](\d+))?", value)
        return checks.version_code(f"{m[1]}.{m[2] or 0}") if m else None

    def machine(
        self,
        header: Header,
        spec: dict[str, Any],
        env: dict[str, str],
        target: str,
        kernel: str | None,
    ) -> tuple[checks.Machine, Guest]:
        cfg = self.cfg
        opts = _opts(cfg, spec)
        variant = opts.get("--variant") or shape.variant_of(spec)
        guest = _guest(
            target, opts.get("--kernel", kernel), opts.get("--arch"), variant
        )
        cluster = spec["kind"] == shape.CLUSTER
        client = guest
        if cluster and spec.get("run_from"):
            role = "server" if spec["servers"] == "combined" else ""
            own = shape.own_build(spec, role or spec["run_from"][:3])
            if own:
                guest = _guest(
                    own.get("target") or target,
                    own.get("kernel"),
                    None,
                    own.get("variant") or "base",
                )
        mds, oss = (int(spec["mds"]), int(spec["oss"])) if cluster else (1, 1)
        counts = {
            "mds": mds,
            "oss": oss,
            "mdts": mds * int(spec["mdts"]),
            "osts": oss * int(spec["osts"]),
            "clients": int(spec["clients"]) if cluster else 1,
        }
        disk = shape._disk_bytes(spec["disk"]) // 1024
        values = {
            "memory": max(0, int(spec["mem"]) - 128 - shape.kdump_mem()) * 1024,
            "nics": int(spec["nics"]),
            "remote_nodes": suite_needs.remote_nodes(spec),
            **dict.fromkeys(checks.SIZES, disk),
        }
        interop = cfg.get("interop") or {}
        if guest.page is not None:
            values["pagesize"] = guest.page
        for facet, role in (("mds1", "mds"), ("ost1", "oss")):
            server = client
            if cluster:
                if spec["servers"] == "combined":
                    role = "server"
                own = shape.own_build(spec, role, interop)
                if own.get("target") or own.get("kernel"):
                    server = _guest(
                        own.get("target") or target, own.get("kernel")
                    )
            if server.page is not None:
                values[f"{facet}_pagesize"] = server.page
        if guest.version is not None:
            values["linux_version"] = guest.version
        if not cfg.get("image_lustre"):
            if (version := self.lustre(self.tree)) is not None:
                values["client_version"] = version
            mgs = "mgs" if cluster and spec["mgs"] == "separate" else "mds"
            for facet, role in (("mds1", "mds"), ("ost1", "oss"), ("mgs", mgs)):
                tree = shape.role_tree(interop, role, self.tree)
                if (version := self.lustre(tree)) is not None:
                    values[f"{facet}_version"] = version
        image_path: Path | None
        if image := opts.get("--image"):
            image_path = Path(image)
        else:
            image_path = guest.image
        commands = (
            _image_commands(image_path)
            if image_path and needs_image(header)
            else None
        )
        fs = shape.backends(cfg, spec)
        machine = checks.Machine(
            counts=counts,
            values=values,
            fstypes={
                "mds1": env.get("MDS1_FSTYPE", env.get("FSTYPE") or fs["mdt"]),
                "ost1": env.get("OST1_FSTYPE", env.get("FSTYPE") or fs["ost"]),
            },
            tools=commands,
            remote=cluster,
            failover=str(spec.get("failover") or "")
            .replace("oss", "ost")
            .split("+"),
            ipv6=int(spec["nics"]) > 1 or bool(spec.get("ipv6")),
            pi=bool(spec.get("ost_pi")),
            fs2=bool(spec.get("fs2")),
            block_mdt=True,
            clientonly=bool(env.get("CLIENTONLY")),
        )
        return machine, guest

    def place(
        self,
        name: str,
        header: Header,
        env: dict[str, str],
    ) -> Placement:
        cfg = self.cfg
        spec = cfg["shapes"][name]
        target = str(spec.get("target") or cfg.get("target") or DEFAULT_TARGET)
        kernel = (
            cfg.get("kernel")
            if target == (cfg.get("target") or DEFAULT_TARGET)
            else None
        )
        try:
            machine, guest = self.machine(header, spec, env, target, kernel)
        except (ValueError, OSError) as exc:
            return Placement(
                name,
                checks.Machine(),
                [checks.Finding("machine", "unknown", str(exc))],
                target,
                str(kernel or ""),
            )
        findings = checks.evaluate(
            header, machine, parallel=env.get("PARALLEL") == "yes"
        )
        result = Placement(name, machine, findings, target, guest.kernel)
        self._size_free(result, header)
        return result

    def _size_free(self, result: Placement, header: Header) -> None:
        cfg = self.cfg
        spec = cfg["shapes"][result.name]
        want = shape._disk_bytes(spec["disk"])
        maximum = max(_MAX_DISK, want)
        for finding in result.findings[:]:
            if finding.field not in checks.FREE or finding.status != "unknown":
                continue
            key = finding.field
            op, need = checks.free_bound(key, header.values[f"requires.{key}"])
            if key.startswith(("mdt_", "ost_")):
                targets = 1
            else:
                counts = result.machine.counts
                targets = counts["mdts" if key.endswith("inodes") else "osts"]
            if op in ("<", "<="):
                if key.endswith("space"):
                    # A formatted target has less than 4/5 of its device free.
                    most = need * 1024 * 5 // 4 // targets // _MIB * _MIB
                    if most >= _MIN_DISK:
                        want = min(want, most)
                continue
            if key.endswith("space") and need * 1024 > maximum * targets:
                result.findings.remove(finding)
                result.findings.append(
                    checks.Finding(
                        key,
                        "skip",
                        f"{key} exceeds the backing capacity of {targets} target(s)",
                    )
                )
                continue
            # Leave room for filesystem overhead. lfs df remains the
            # authority on a formatted filesystem's available capacity.
            # An ldiskfs MDT has about half its device free.
            unit_bytes = (16 << 10) if key.endswith("inodes") else 1024
            part = 4 if key == "mdt_free_space" else 9
            estimated = (
                max(0, need) * unit_bytes * 10 + targets * part - 1
            ) // (targets * part)
            want = min(
                maximum, max(want, (estimated + _MIB - 1) // _MIB * _MIB)
            )
        if want != shape._disk_bytes(spec["disk"]):
            result.name = shape.register_shape(
                cfg["shapes"],
                f"{result.name}-free",
                {**spec, "disk": f"{want // _MIB}M"},
            )


def isolated(header: Header) -> bool:
    return bool(header.words("fills"))


def comparisons(
    suite: str, test: str, needs: suite_needs.Needs
) -> dict[str, list[str]]:
    """Classify existing queue table entries and leave stale values visible."""
    different = suite_needs.differences(suite, test, needs)
    same = []
    retained = []

    def compare(
        key: str, op: str, value: str, *, cluster: bool = False
    ) -> None:
        fields = suite_needs._placement_fields(key, needs)
        label = f"{key} {op} {value}".strip()
        if not fields:
            retained.append(label)
        elif (
            suite_needs._bound_difference(
                key, op, value, needs, cluster=cluster
            )
            is None
        ):
            same.append(f"{'/'.join(fields)} ({label})")

    for key, op, value in shape.parse_need(
        shape.SUBTEST_NEEDS.get(suite, {}).get(test, "")
    ):
        if key != shape.CLUSTER:
            compare(key, op, value)
        elif value == shape.REMOTE_SPEC.partition(":")[2] and needs.says_remote:
            if needs.wants_remote:
                same.append("remote_client (subtest true)")
        else:
            for setting, bound in suite_needs._cluster_settings(value).items():
                compare(
                    setting,
                    ">="
                    if setting
                    in {
                        "mdts",
                        "osts",
                        "mds",
                        "oss",
                        "clients",
                        "disk",
                        "nics",
                        "mem",
                    }
                    else "=",
                    bound,
                    cluster=True,
                )
    if test in shape.PI_SUBTESTS.get(suite, ()):
        if "devices" not in needs.fields:
            retained.append("devices (subtest [pi])")
        elif "pi" in needs.devices:
            same.append("devices (subtest [pi])")
    if (osts := shape.SUITE_OSTS.get(suite)) is not None:
        compare("osts", ">=", str(osts))
    if (mem := shape.SUITE_MEM.get(suite)) is not None:
        compare("mem", ">=", str(mem))
    return {"overridden": different, "redundant": same, "retained": retained}


def choose(
    spec: suite_plan.SuiteSpec,
    test: str,
    inventory: Inventory,
    needs: suite_needs.Needs | None,
    original_shape: str,
) -> Placement:
    """Use the queue's placement, then check the resulting guest."""
    from .suite_queue import subtest_shape

    cfg = inventory.cfg
    header = needs.header if needs and needs.header else Header(Path(), {})
    try:
        checks.requirements(header)
    except ValueError as exc:
        return Placement(
            spec.shape or original_shape,
            checks.Machine(),
            [checks.Finding("requires", "error", str(exc))],
            "",
            "",
        )
    if needs and not needs.fstype and needs.fields.intersection(checks.FSTYPES):
        return Placement(
            spec.shape or original_shape,
            checks.Machine(),
            [
                checks.Finding(
                    "fstype",
                    "skip",
                    "no common backend meets fstype, mds1_fstype and ost1_fstype",
                )
            ],
            "",
            "",
        )
    if needs and needs.fstype == ["zfs"] and cfg.get("zfs_problem"):
        return Placement(
            spec.shape or original_shape,
            checks.Machine(),
            [checks.Finding("fstype", "skip", str(cfg["zfs_problem"]))],
            "",
            "",
        )
    name = subtest_shape(
        spec, test, cfg, needs=needs, original_shape=original_shape
    )
    name = name or spec.shape or original_shape
    env = dict(v.split("=", 1) for v in spec.env)
    return inventory.place(name, header, env)


def base_exception(test: str, headers: dict[str, suite_needs.Needs]) -> str:
    base = suite_plan.basetest(test)
    needs = headers.get(base) if base != test else None
    ticket = (
        needs.header.values.get("always_except")
        if needs and needs.header
        else None
    )
    if ticket and re.fullmatch(r"[A-Z]+-[0-9]+", ticket):
        return f"{ticket} (base subtest {base})"
    return ""
