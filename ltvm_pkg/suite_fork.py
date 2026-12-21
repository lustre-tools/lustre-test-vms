"""Fork eligibility and compatibility inputs for suite queue jobs."""

from __future__ import annotations

import functools
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import suite_changes, suite_plan, suite_run, suite_shape, vm_fork
from .cli.util import arch_for
from .lustre_build import staging_path
from .qemu_config import QEMU_PACKAGE
from .vm_state import (
    DEFAULT_TARGET,
    qemu_binary_for_arch,
    qemu_machine_for_arch,
    resolve_os_artifacts,
)

# Suites whose setup can use an inherited single-node mount. The test
# bodies still need to be checked for power and network operations.
_SUITES = {
    "sanity",
    "sanityn",
    "sanity-dom",
    "sanity-lfsck",
    "replay-single",
    "replay-ost-single",
    "replay-dual",
    "recovery-small",
}
_HOST_OP = re.compile(
    r"\b(?:reboot|kexec|shutdown|poweroff|power_off|ltvm-power|sysrq-trigger|"
    r"switch_net|lnet_selftest|lctl_lnet_selftest)\b"
)
_REMOTE_ENV = re.compile(
    r"^(?:R?CLIENTS?|(?:MDS|OSS|MGS|OST)(?:[0-9]+)?(?:_HOST|_NID)?|"
    r"NETTYPE|LNET_NETWORKS|PDSH|PDSH_RCMD_TYPE)=",
    re.IGNORECASE,
)
_LOCAL_CREATE_OPTS = {
    "--no-kdump",
    "--kdump",
    "--no-pin",
    "--pin",
    "--no-l3-bind",
    "--l3-bind",
    "--page-reporting",
    "--no-ksm",
}


def host_problem() -> str | None:
    if (
        sys.platform != "linux"
        or platform.machine() not in ("x86_64", "amd64")
        or "accel=kvm" not in qemu_machine_for_arch()
    ):
        return "forks require Linux x86-64 with KVM"
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        return "KVM is unavailable"
    qemu = qemu_binary_for_arch()
    try:
        version = subprocess.run(
            [qemu, "--version"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return "the ltvm QEMU package is unavailable"
    if version.returncode or f"({QEMU_PACKAGE})" not in version.stdout:
        return f"forks require QEMU {QEMU_PACKAGE}"
    return None


def mount_env(spec: dict[str, Any], job: dict[str, Any]) -> list[str]:
    env, _ = suite_run.split_selection(
        suite_shape.env(spec) + list(job.get("env") or [])
    )
    return env


@functools.lru_cache(maxsize=32)
def _suite_functions(tree: Path, suite: str) -> dict[str, str]:
    script = suite_plan.suite_script(tree, suite)
    if script is None:
        return {}
    functions, _ = suite_changes.functions(script.read_text(errors="replace"))
    for path in script.with_suffix(".d").glob("*.ltsh"):
        extra, _ = suite_changes.functions(path.read_text(errors="replace"))
        functions.update(extra)
    return functions


def _test_problem(tree: str, job: dict[str, Any]) -> str | None:
    suite = job["suite"]
    if suite not in _SUITES:
        return "the suite needs its own setup or network"
    selected = job.get("tests") or job.get("only")
    if not tree or not selected:
        return "the job has no inspectable subtest selection"
    try:
        funcs = _suite_functions(Path(tree), suite)
    except OSError:
        return "the test scripts are unavailable"
    todo = [f"test_{test}" for test in selected]
    if any(name not in funcs for name in todo):
        return "a subtest could not be checked for host operations"
    seen = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        body = re.sub(r"(?m)(?:^|[ \t]+)#.*$", "", funcs[name])
        if _HOST_OP.search(body):
            return "a subtest needs guest reboot or a shared network"
        todo.extend(
            word for word in re.findall(r"[\w-]+", body) if word in funcs
        )
    return None


def job_problem(
    cfg: dict[str, Any], spec: dict[str, Any], job: dict[str, Any], tree: str
) -> str | None:
    cluster = spec["kind"] == suite_shape.CLUSTER
    if spec.get("failover"):
        return "failover"
    if cluster and (cfg.get("interop") or spec.get("selinux")):
        return "mixed node builds"
    env = mount_env(spec, job)
    if cfg.get("zfs") or any(item == "FSTYPE=zfs" for item in env):
        return "ZFS mounts"
    if cfg.get("timewarp") or cfg.get("snapshots"):
        return "time warp or per-VM snapshots"
    if (
        spec.get("ost_pi")
        or spec.get("nvme")
        or spec.get("ipv6")
        or suite_shape.nic_args(spec)
    ):
        return "extra network or storage devices"
    for opt in (
        cfg.get("cluster_create_opts" if cluster else "create_opts") or []
    ):
        if opt not in _LOCAL_CREATE_OPTS:
            return f"create option {opt}"
    if cfg.get("cluster_deploy_opts" if cluster else "deploy_opts"):
        return "custom deployment"
    target = spec.get("target") or cfg.get("target") or DEFAULT_TARGET
    if arch_for(target, None) != "x86_64":
        return "guest architecture"
    if "FAILURE_MODE=HARD" in env:
        return "hard failure mode can power cycle nodes"
    if any(_REMOTE_ENV.match(e) for e in env):
        return "shared network settings"
    return _test_problem(tree, job)


def inputs(
    cfg: dict[str, Any],
    spec: dict[str, Any],
    job: dict[str, Any],
    create: list[str],
    deploy: list[list[str]],
) -> dict[str, Any]:
    target = spec.get("target") or cfg.get("target") or DEFAULT_TARGET
    variant = suite_shape.SELINUX_VARIANT if spec.get("selinux") else "base"
    kernel = (
        cfg.get("kernel")
        if target == (cfg.get("target") or DEFAULT_TARGET)
        else None
    )
    arts = resolve_os_artifacts(target, kernel=kernel, variant=variant)
    tree = spec.get("lustre_tree") or cfg.get("lustre_tree")
    staging = (
        staging_path(
            tree,
            target,
            arch=arts.arch,
            kernel=arts.kernel.parent.name,
            variant=variant,
        )
        if tree and not cfg.get("image_lustre")
        else None
    )
    for flag in ("--wait", "--disk-floor"):
        if flag in create:
            i = create.index(flag)
            create = create[:i] + create[i + 2 :]
    return {
        "version": 4,
        "create": create,
        "deploy": deploy,
        "image": vm_fork.file_id(arts.image),
        "kernel": vm_fork.file_id(arts.kernel),
        "qemu": vm_fork.file_id(Path(qemu_binary_for_arch(arts.arch))),
        "machine": qemu_machine_for_arch(arts.arch),
        "backend": "ldiskfs",
        "mount": mount_env(spec, job),
        "suite": job["suite"],
        "slow": bool(cfg.get("slow") or spec.get("slow")),
        "short_timeouts": bool(cfg.get("short_timeouts")),
        "staging": [str(staging.resolve()), vm_fork.staging_id(staging)]
        if staging
        else None,
    }
