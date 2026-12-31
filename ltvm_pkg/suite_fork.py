"""Fork eligibility and compatibility inputs for suite queue jobs."""

from __future__ import annotations

import functools
import itertools
import json
import mmap
import os
import platform
import re
import subprocess
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from . import (
    disk_floor,
    fork_net,
    shmrdma,
    staging_sources,
    suite_run,
    suite_shape,
    vm_fork,
    vm_state,
    whpx_create,
)
from .cli.util import arch_for
from .host_setup import is_macos
from .lustre_build import staging_path
from .nic_spec import NicSpec
from .vm_state import (
    DEFAULT_TARGET,
    DISK_SIZE_BYTES,
    OSArtifacts,
    accel_for,
    qemu_binary_for_arch,
    qemu_machine_for_arch,
    resolve_os_artifacts,
)

# Subtests that fail on a fork though Lustre does nothing wrong.
_ORDINARY_TESTS = {
    # It looks for an eviction with `lfs df`, which Lustre may answer from
    # a statfs up to 2 s old.  A fork is about 0.2 s faster to get there,
    # which is enough to do so on nearly every run.
    ("replay-vbr", "5c"): "replay-vbr 5c races with the statfs cache",
}
# A mounted template that serves more jobs than this is worth its build.
BASE_MAX_JOBS = 3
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


def split_switch_opts(
    opts: list[str], *, include_external: bool = False
) -> tuple[list[str], list[str]]:
    """Split out ltvm-managed switches, or all switches for RAM accounting."""
    switch: list[str] = []
    rest: list[str] = []
    left = iter(opts)
    for opt in left:
        name, given, value = opt.partition("=")
        if name == "--nic" or (include_external and name == "--node-nic"):
            words = [opt] if given else [opt, *itertools.islice(left, 1)]
            try:
                spec = value if given else words[-1]
                if name == "--node-nic":
                    spec = spec.partition("=")[2]
                nic = NicSpec.parse(spec)
            except ValueError:
                rest += words
                continue
            external = (
                nic.socket or nic.subnet or nic.subnet6 or nic.node is not None
            )
            shared = nic.on_switch and (include_external or not external)
            (switch if shared else rest).extend(words)
        elif opt in ("--shmrdma", "--shmrdma=auto") or (
            include_external and name == "--shmrdma" and value
        ):
            switch.append(opt)
        else:
            rest.append(opt)
    return switch, rest


def host_arch() -> str:
    """The architecture of the guests this host can fork."""
    if is_macos() or platform.machine() in ("aarch64", "arm64"):
        return "aarch64"
    return "x86_64"


def _contains(binary: str, text: bytes) -> bool:
    with (
        open(binary, "rb") as f,
        mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as image,
    ):
        return image.find(text) != -1


@functools.cache
def _has_vnet_hdr(qemu: str, *_ident: int) -> bool:
    """Whether ``-netdev stream`` of *qemu* has ltvm's vnet-hdr option.
    *_ident*, the rest of its file_id, is there for the cache: a queue
    outlives an installed QEMU."""
    try:
        # The name QEMU's generated option parser looks for.
        return _contains(qemu, b"vnet-hdr\0")
    except (OSError, ValueError):
        return False


def host_problem() -> str | None:
    arch = host_arch()
    accel = accel_for(arch)
    if accel != ("hvf" if is_macos() else "kvm"):
        return "the selected accelerator cannot run forks"
    qemu = qemu_binary_for_arch(arch)
    if accel == "hvf":
        return _probe(qemu, arch, "HVF")
    try:
        # The Linux patch uses this switch and has no QMP property.
        if not _contains(qemu, b"QEMU_TEMPLATE_ANON_RECLAIM\0"):
            return "QEMU lacks the private page reporting patch"
    except (OSError, ValueError):
        return "the QEMU executable is unavailable"
    return _probe(qemu, arch, "KVM")


def _probe(qemu: str, arch: str, accel: str) -> str | None:
    """Why *qemu* cannot start a guest the way a fork is started."""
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
                    f"{qemu_machine_for_arch(arch)},memory-backend=pc.ram",
                    *(["-cpu", "host"] if accel == "HVF" else []),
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
        return f"QEMU could not check {accel} fork support"
    if result.returncode:
        return (
            f"QEMU could not start a {accel} machine with private RAM and "
            "networking"
        )
    answers = {r.get("id"): r["return"] for r in replies if "return" in r}
    if accel == "KVM" and not answers.get("kvm", {}).get("enabled"):
        return "KVM is unavailable"
    if "migration" not in answers:
        return "QEMU cannot migrate device state separately from shared RAM"
    return None


def shared_ram(create: list[str]) -> bool:
    return bool(split_switch_opts(create, include_external=True)[0])


def mount_env(spec: dict[str, Any], job: dict[str, Any]) -> list[str]:
    env, _ = suite_run.split_selection(
        suite_shape.env(spec) + list(job.get("env") or [])
    )
    return env


def job_problem(
    cfg: dict[str, Any], spec: dict[str, Any], job: dict[str, Any]
) -> str | None:
    """Why *job* needs an ordinary VM.  What its suite does to the mount
    or the nodes is never a reason: in an ordinary run auster also mounts
    Lustre before the suite starts, and a suite that formats or reboots
    does so on the fork's own disks."""
    cluster = spec["kind"] == suite_shape.CLUSTER
    opts = suite_shape.create_opts(cfg, spec["kind"])
    if problem := whpx_create.fork_problem(opts):
        return problem
    if cluster and suite_shape.mixed_builds(cfg, spec):
        return "mixed node builds"
    env = mount_env(spec, job)
    if set(suite_shape.backends(cfg, spec).values()) != {"ldiskfs"} or any(
        item == "FSTYPE=zfs" for item in env
    ):
        return "ZFS mounts"
    if cfg.get("snapshots"):
        return "per-VM snapshots"
    if is_macos() and (spec.get(suite_shape.RDMA) or shared_ram(opts)):
        return "shared memory devices on macOS"
    # A cluster fork gets a shmrdmad of its own.
    if not cluster and suite_shape.device_args(spec):
        return "extra devices or boot arguments"
    if (
        cluster
        and (spec.get(suite_shape.RDMA) or shared_ram(opts))
        and shmrdma.replaceable(
            str(vm_state.SOCKETS / ".fn-"), {0, os.geteuid()}
        )
    ):
        return "a VM directory other users can replace"
    if (
        spec.get("ost_pi")
        or spec.get("nvme")
        or spec.get("ipv6")
        or suite_shape.nic_args(spec)
    ):
        return "extra network or storage devices"
    for opt in split_switch_opts(opts)[1] if cluster else opts:
        # Every fork on a Mac runs without nesting (so --nesting, which
        # is not in the list below, gets ordinary VMs).
        if opt == "--disable-nesting" and is_macos():
            continue
        if opt not in _LOCAL_CREATE_OPTS:
            return f"create option {opt}"
    if cfg.get("cluster_deploy_opts" if cluster else "deploy_opts"):
        return "custom deployment"
    target = spec.get("target") or cfg.get("target") or DEFAULT_TARGET
    if arch_for(target, None) != host_arch():
        return "guest architecture"
    if any(_REMOTE_ENV.match(e) for e in env):
        return "shared network settings"
    tests = job.get("tests") or job.get("only")
    for (suite, test), why in _ORDINARY_TESTS.items():
        if job["suite"] == suite and (not tests or test in tests):
            return why
    if cluster and (problem := fork_net.problem()):
        return f"no fork network: {problem}"
    return None


STALE = "the Lustre build is older than its source tree"


def stale(key: dict[str, Any]) -> bool:
    """Whether a deploy would rebuild or refresh the staging of *key*.
    No template is ever saved under such a key."""
    return bool(key.get("staging")) and key["staging"][1] is None


class _Shared:
    """One staging check for all the forks waiting for one.

    A check serves only those who asked before it began, so each caller
    sees every edit made before it asked.  One runs at a time: threads
    that walk the tree together take turns at the GIL for each file, and
    eight of them took 50 times as long as one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turn = threading.Lock()
        self._next: dict[Any, Future[list[Any]]] = {}

    def get(self, key: Any, check: Callable[[], list[Any]]) -> list[Any]:
        with self._lock:
            answer = self._next.get(key)
            first = answer is None
            if answer is None:
                answer = self._next[key] = Future()
        if first:
            try:
                with self._turn:
                    with self._lock:
                        del self._next[key]
                    answer.set_result(check())
            except BaseException as e:
                with self._lock:
                    if self._next.get(key) is answer:
                        del self._next[key]
                answer.set_exception(e)
        return answer.result()


_checks = _Shared()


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
    target, kernel, variant = suite_shape.guest_build(cfg, spec)
    target = target or DEFAULT_TARGET
    arts = resolve_os_artifacts(
        target, arch=arch_for(target), kernel=kernel, variant=variant
    )
    return target, variant, arts


def group(spec: dict[str, Any], job: dict[str, Any]) -> str:
    """The jobs of one queue with the same *inputs* have the same group."""
    machine = {k: v for k, v in spec.items() if k != "slow"}
    return json.dumps([machine, mount_env(spec, job)], sort_keys=True)


def layout(spec: dict[str, Any]) -> vm_fork.Layout:
    """The disks a fork of a base template uses for *spec*."""
    disk = spec.get("disk")
    return vm_fork.Layout(
        *suite_shape.single_disks(spec),
        disk_floor.parse_size(disk) if disk else DISK_SIZE_BYTES,
    )


def base_group(cfg: dict[str, Any], spec: dict[str, Any]) -> str | None:
    """The jobs whose shapes can start from one base template: unmounted,
    with the disks of every shape.  None when *spec* cannot."""
    if spec["kind"] != suite_shape.SINGLE:
        return None
    # Time warp's guest options are part of its own templates.
    if cfg.get("timewarp") or cfg.get("timewarp_shapes"):
        return None
    base = suite_shape.base_spec(spec)
    want = layout(spec)
    have = layout({**base, "disk": cfg.get("disk_size")})
    # A guest takes a disk that grew, not one that shrank.
    if (
        want.mdts + want.osts > have.mdts + have.osts
        or want.disk_size < have.disk_size
    ):
        return None
    return json.dumps(["base", base], sort_keys=True)


def use_bases(jobs: list[tuple[dict[str, Any], str | None]]) -> None:
    """Move the forked *jobs*, each with its base_group, to the base
    template where their own mounted ones would each serve few jobs."""
    nodes: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for job, base in jobs:
        if base:
            groups = nodes.setdefault(base, {})
            groups.setdefault(job["fork_group"], []).append(job)
    for base, groups in nodes.items():
        small = [g for g in groups.values() if len(g) <= BASE_MAX_JOBS]
        if len(small) > 1:
            for job in (job for group in small for job in group):
                job["fork_group"] = base
                job["fork_base"] = True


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
    if problem := whpx_create.fork_problem(
        suite_shape.create_opts(cfg, spec["kind"])
    ):
        raise RuntimeError(problem)
    base = bool(job.get("fork_base"))
    target, variant, arts = artifacts(cfg, spec)
    tree = spec.get("lustre_tree") or cfg.get("lustre_tree")
    staging = None
    if tree and not cfg.get("image_lustre"):
        zfs = suite_shape.on_zfs(cfg, spec)
        which = (tree, target, str(arts.kernel), variant, zfs)
        checked = {} if checked is None else checked
        if which not in checked:
            checked[which] = _checks.get(
                which,
                lambda: _staging(Path(tree), target, arts, variant, zfs),
            )
        staging = checked[which]
    for flag in ("--wait", "--disk-floor"):
        if flag in create:
            i = create.index(flag)
            create = create[:i] + create[i + 2 :]
    qemu = vm_fork.file_id(Path(qemu_binary_for_arch(arts.arch)))
    vnet_hdr = spec["kind"] == suite_shape.CLUSTER and _has_vnet_hdr(*qemu)
    return {
        "host": vm_fork.host_inputs(),
        "create": create,
        "deploy": deploy,
        "image": vm_fork.file_id(arts.image),
        "kernel": vm_fork.file_id(arts.kernel),
        "qemu": qemu,
        "machine": qemu_machine_for_arch(arts.arch),
        # Its saved device state is part of the template.
        "shmrdmad": shmrdma.daemon_digest() if shared_ram(create) else "",
        "backend": "ldiskfs",
        # A base is saved before the mount, which each fork makes.
        "mount": None if base else mount_env(spec, job),
        "short_timeouts": not base and bool(cfg.get("short_timeouts")),
        # Part of the key only when set, so other templates stay valid.
        **({"real_nids": True} if cfg.get("real_nids") and not base else {}),
        # Whether the nodes' network carries offload headers.
        **({"vnet_hdr": True} if vnet_hdr else {}),
        "staging": staging,
    }
