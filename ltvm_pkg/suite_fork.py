"""Fork eligibility and compatibility inputs for suite queue jobs."""

from __future__ import annotations

import functools
import json
import mmap
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import (
    staging_sources,
    suite_changes,
    suite_plan,
    suite_run,
    suite_shape,
    vm_fork,
)
from .cli.util import arch_for
from .lustre_build import staging_path
from .vm_state import (
    DEFAULT_TARGET,
    OSArtifacts,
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
    r"\b(?:reboot(?:_node)?|kexec|shutdown(?:_node)?|poweroff|power_(?:off|on)|"
    r"POWER_(?:DOWN|UP)|ltvm-power|sysrq-trigger|"
    r"switch_net|lnet_selftest|lctl_lnet_selftest)\b"
)
# A message's text, unless it is piped on or runs a command itself.
_MESSAGE = re.compile(
    r"\b(?:echo|log|error(?:_noexit|_ignore|_exit)?|skip(?:_env)?)[ \t]+"
    r'"(?:[^"\\`$]|\\.|\$(?!\())*"(?![ \t]*\|)'
)
_HARD_FAIL = re.compile(r"\bFAILURE_MODE=[\"']?HARD\b")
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
    machine = qemu_machine_for_arch()
    if "accel=kvm" not in machine.split(","):
        return "the selected accelerator cannot run KVM forks"
    qemu = qemu_binary_for_arch()
    try:
        with open(qemu, "rb") as binary:
            with mmap.mmap(
                binary.fileno(), 0, access=mmap.ACCESS_READ
            ) as image:
                # The Linux patch uses this switch and has no QMP property.
                if image.find(b"QEMU_TEMPLATE_ANON_RECLAIM\0") == -1:
                    return "QEMU lacks the private page reporting patch"
    except (OSError, ValueError):
        return "the QEMU executable is unavailable"

    commands = (
        {"execute": "qmp_capabilities"},
        {"execute": "query-kvm", "id": "kvm"},
        {
            "execute": "migrate-set-capabilities",
            "arguments": {
                "capabilities": [
                    {"capability": "x-ignore-shared", "state": True}
                ],
            },
            "id": "migration",
        },
        {"execute": "quit"},
    )
    try:
        with tempfile.TemporaryDirectory(
            prefix="ltvm-fork-", dir="/tmp"
        ) as directory:
            ram = Path(directory) / "ram"
            with ram.open("wb") as f:
                f.truncate(64 << 20)
            result = subprocess.run(
                [
                    qemu,
                    "-machine",
                    f"{machine},memory-backend=pc.ram",
                    "-m",
                    "64M",
                    "-no-user-config",
                    "-nodefaults",
                    "-display",
                    "none",
                    "-object",
                    f"memory-backend-file,id=pc.ram,mem-path={str(ram).replace(',', ',,')},"
                    "size=64M,share=off,readonly=on,rom=off",
                    "-netdev",
                    "user,id=management,restrict=on",
                    "-netdev",
                    "stream,id=lan,addr.type=unix,server=on,addr.path="
                    + str(ram.with_name("lan")).replace(",", ",,"),
                    "-device",
                    "virtio-balloon-pci,free-page-reporting=on",
                    "-S",
                    "-qmp",
                    "stdio",
                ],
                input="".join(json.dumps(cmd) + "\n" for cmd in commands),
                capture_output=True,
                text=True,
                timeout=5,
            )
        replies = [json.loads(line) for line in result.stdout.splitlines()]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "QEMU could not check KVM fork support"
    if result.returncode:
        return (
            "QEMU could not start a KVM machine with private RAM and networking"
        )
    answers = {r.get("id"): r["return"] for r in replies if "return" in r}
    if not answers.get("kvm", {}).get("enabled"):
        return "KVM is unavailable"
    if "migration" not in answers:
        return "QEMU cannot migrate device state separately from shared RAM"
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


@functools.lru_cache(maxsize=4096)
def _subtest_problem(tree: Path, suite: str, test: str) -> str | None:
    funcs = _suite_functions(tree, suite)
    todo = [f"test_{test}"]
    if todo[0] not in funcs:
        return "a subtest could not be checked for host operations"
    seen = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        body = re.sub(r"(?m)(?:^|[ \t]+)#.*$", "", funcs[name])
        body = _MESSAGE.sub("", body)
        if _HARD_FAIL.search(body):
            return "a subtest sets hard failure mode and can power cycle nodes"
        if _HOST_OP.search(body):
            return "a subtest needs guest reboot or a shared network"
        todo.extend(
            word for word in re.findall(r"[\w-]+", body) if word in funcs
        )
    return None


def _test_problem(tree: str, job: dict[str, Any]) -> str | None:
    suite = job["suite"]
    if suite not in _SUITES:
        return "the suite needs its own setup or network"
    selected = job.get("tests") or job.get("only")
    if not tree or not selected:
        return "the job has no inspectable subtest selection"
    try:
        for test in selected:
            if problem := _subtest_problem(Path(tree), suite, test):
                return problem
    except OSError:
        return "the test scripts are unavailable"
    return None


def refused_tests(
    cfg: dict[str, Any],
    spec: dict[str, Any],
    suite: str,
    env: list[str],
    tests: list[str],
    tree: str,
) -> set[str]:
    """Those of *tests* that alone keep a job of them from forking; none
    when the shape or the suite cannot fork whatever it runs."""
    if suite not in _SUITES or not tree:
        return set()
    if _shape_problem(cfg, spec, {"suite": suite, "env": env}):
        return set()
    try:
        return {t for t in tests if _subtest_problem(Path(tree), suite, t)}
    except OSError:
        return set()


def _shape_problem(
    cfg: dict[str, Any], spec: dict[str, Any], job: dict[str, Any]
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
    return None


def job_problem(
    cfg: dict[str, Any], spec: dict[str, Any], job: dict[str, Any], tree: str
) -> str | None:
    return _shape_problem(cfg, spec, job) or _test_problem(tree, job)


STALE = "the Lustre build is older than its source tree"


def stale(key: dict[str, Any]) -> bool:
    """Whether a deploy would rebuild or refresh the staging of *key*.
    No template is ever saved under such a key."""
    return bool(key.get("staging")) and key["staging"][1] is None


def _staging(
    tree: Path, target: str, arts: OSArtifacts, variant: str, zfs: bool
) -> list[Any]:
    """The staging a deploy of *tree* would ship and its identity, None
    when the deploy would build or refresh it first."""
    from .cli.deploy import staging_is_fresh
    from .target_config import TargetConfig

    kernel = arts.kernel.parent.name
    staging = staging_path(
        tree, target, arch=arts.arch, kernel=kernel, variant=variant
    )
    # The identity comes last: a build that ends in between changes it.
    try:
        fresh = staging_is_fresh(
            staging,
            tree,
            tc=TargetConfig(target, arch=arts.arch, variant=variant),
            target=target,
            kernel=kernel,
            want_zfs=zfs,
            zfs_version=None,
            quiet=True,
        ) and not staging_sources.needs_refresh(staging, tree)
        ident = vm_fork.staging_id(staging) if fresh else None
    except OSError:
        # A running build replaces the files under the check.
        ident = None
    return [str(staging.resolve()), ident]


def artifacts(
    cfg: dict[str, Any], spec: dict[str, Any]
) -> tuple[str, str, OSArtifacts]:
    """The target and variant of a shape's guests, and what they boot."""
    target = spec.get("target") or cfg.get("target") or DEFAULT_TARGET
    variant = suite_shape.SELINUX_VARIANT if spec.get("selinux") else "base"
    kernel = (
        cfg.get("kernel")
        if target == (cfg.get("target") or DEFAULT_TARGET)
        else None
    )
    arts = resolve_os_artifacts(target, kernel=kernel, variant=variant)
    return target, variant, arts


def group(spec: dict[str, Any], job: dict[str, Any]) -> str:
    """The jobs of one queue with the same *inputs* have the same group."""
    machine = {k: v for k, v in spec.items() if k != "slow"}
    return json.dumps([machine, mount_env(spec, job)], sort_keys=True)


def inputs(
    cfg: dict[str, Any],
    spec: dict[str, Any],
    job: dict[str, Any],
    create: list[str],
    deploy: list[list[str]],
    checked: dict[Any, list[Any]] | None = None,
) -> dict[str, Any]:
    """What decides a template's content.  Not the suite or SLOW: auster
    formats and mounts by itself, before it runs any suite, and only the
    suites and their subtest filter read SLOW.  *checked* shares the staging
    check between the calls of one pass; never keep it longer, or it
    would hide an edit."""
    target, variant, arts = artifacts(cfg, spec)
    tree = spec.get("lustre_tree") or cfg.get("lustre_tree")
    staging = None
    if tree and not cfg.get("image_lustre"):
        zfs = bool(cfg.get("zfs"))
        which = (tree, target, str(arts.kernel), variant, zfs)
        checked = {} if checked is None else checked
        if which not in checked:
            checked[which] = _staging(Path(tree), target, arts, variant, zfs)
        staging = checked[which]
    for flag in ("--wait", "--disk-floor"):
        if flag in create:
            i = create.index(flag)
            create = create[:i] + create[i + 2 :]
    return {
        "host": vm_fork.host_inputs(),
        "create": create,
        "deploy": deploy,
        "image": vm_fork.file_id(arts.image),
        "kernel": vm_fork.file_id(arts.kernel),
        "qemu": vm_fork.file_id(Path(qemu_binary_for_arch(arts.arch))),
        "machine": qemu_machine_for_arch(arts.arch),
        "backend": "ldiskfs",
        "mount": mount_env(spec, job),
        "short_timeouts": bool(cfg.get("short_timeouts")),
        "staging": staging,
    }
