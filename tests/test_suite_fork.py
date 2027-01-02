import contextlib
import fcntl
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ltvm_pkg import (
    admission,
    fork_cache,
    fork_net,
    mem_packing,
    nic_cmdline,
    qemu_run,
    queue_base,
    queue_command,
    queue_forks,
    queue_machines,
    queue_ops,
    queue_plan,
    queue_watch,
    shmlink,
    shmrdma,
    suite_fork,
    suite_queue,
    suite_run,
    suite_schedule,
    suite_shape,
    vm_claim,
    vm_commands,
    vm_fork,
    vm_launch,
    vm_state,
    whpx,
)
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.queue_job import Job
from ltvm_pkg.vm_net import ssh_endpoint
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.host_marks import needs_bash4, x86_host  # noqa: F401

_probe_host = suite_fork.host_problem


@pytest.fixture(autouse=True)
def _linux_host(monkeypatch):
    """Fork x86_64 guests under KVM, whatever the suite runs on."""
    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "x86_64")
    monkeypatch.setattr(vm_fork, "is_macos", lambda: False)


@pytest.fixture
def portable_copy(monkeypatch):
    """Copy disks without GNU cp's options, which only Linux hosts have."""
    if sys.platform != "linux":
        monkeypatch.setattr(
            vm_fork,
            "_copy_disk",
            lambda source, dest, reflink: shutil.copyfile(source, dest),
        )


def test_mount_check_retries_before_ssh_login(monkeypatch):
    vm = VMInfo("vf1", "10.77.0.15")
    responses = iter(
        [
            subprocess.CompletedProcess(
                [], 255, "", "Connection timed out during banner exchange"
            ),
            subprocess.CompletedProcess(
                [], 0, "export MOUNT=/mnt/lustre\n", ""
            ),
        ]
    )
    delays = []
    monkeypatch.setattr(vm_commands, "_os_family_for_vm", lambda *args: "rpm")
    monkeypatch.setattr(
        suite_run, "_ssh", lambda *args, **kwargs: next(responses)
    )
    monkeypatch.setattr(suite_run.time, "sleep", delays.append)
    assert (
        suite_run.check_inherited_mount(vm, []) == "export MOUNT=/mnt/lustre\n"
    )
    assert delays == [2]


@pytest.mark.parametrize(
    ("macos", "accel", "patched", "migration", "problem"),
    [
        (False, "kvm", True, True, None),
        (False, "kvm", False, True, "private page reporting patch"),
        (False, "kvm", True, False, "migrate device state"),
        (False, "hvf", True, True, "accelerator"),
        (False, "whpx", True, True, "accelerator"),
        (True, "hvf", False, True, None),
        (True, "hvf", False, False, "migrate device state"),
        (True, "tcg", False, True, "accelerator"),
    ],
)
def test_host_probes_features(
    tmp_path, monkeypatch, macos, accel, patched, migration, problem
):
    qemu = tmp_path / "qemu"
    qemu.write_bytes(
        b"QEMU_TEMPLATE_ANON_RECLAIM\0" if patched else b"ltvm-11.2.0-1"
    )
    arches = []
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(suite_fork, "is_macos", lambda: macos)
    monkeypatch.setattr(
        suite_fork,
        "qemu_binary_for_arch",
        lambda arch: arches.append(arch) or str(qemu),
    )
    monkeypatch.setattr(suite_fork, "accel_for", lambda arch: accel)
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv)
        replies = [{"id": "kvm", "return": {"enabled": not macos}}]
        if migration:
            replies.append({"id": "migration", "return": {}})
        return subprocess.CompletedProcess(
            argv, 0, "\n".join(json.dumps(r) for r in replies)
        )

    monkeypatch.setattr(suite_fork.subprocess, "run", probe)
    found = _probe_host()
    if problem is None:
        assert found is None
    else:
        assert found is not None and problem in found
    assert len(calls) == int(
        accel == "hvf" if macos else patched and accel == "kvm"
    )
    assert set(arches) <= {"aarch64" if macos else "x86_64"}


def test_arm64_linux_forks_its_own_guests(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.delenv("LTVM_FORCE_TCG", raising=False)
    qemu = tmp_path / "qemu"
    qemu.write_bytes(b"QEMU_TEMPLATE_ANON_RECLAIM\0")
    monkeypatch.setattr(
        suite_fork,
        "qemu_binary_for_arch",
        lambda arch: str(qemu) if arch == "aarch64" else pytest.fail(arch),
    )
    probed = []
    monkeypatch.setattr(suite_fork, "_probe", lambda *a: probed.append(a))
    assert _probe_host() is None
    assert probed == [(str(qemu), "aarch64", "KVM")]
    cfg = {"target": "rocky9"}
    spec = suite_shape.single_default(cfg)
    job = Job(id="1", suite="sanity", tests=["1"], env=[])
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "aarch64")
    assert suite_fork.job_problem(cfg, spec, job) is None
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "x86_64")
    assert suite_fork.job_problem(cfg, spec, job) == "guest architecture"


def test_a_mac_forks_its_own_guests(monkeypatch):
    monkeypatch.setattr(shmrdma, "replaceable", lambda *a: None)
    monkeypatch.setattr(suite_fork, "is_macos", lambda: True)
    cfg = {"target": "rocky9"}
    spec = suite_shape.single_default(cfg)
    job = Job(id="1", suite="sanity", tests=["1"], env=[])
    assert suite_fork.job_problem(cfg, spec, job) == "guest architecture"
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "aarch64")
    assert suite_fork.job_problem(cfg, spec, job) is None
    nested = {**cfg, "create_opts": ["--disable-nesting"]}
    assert suite_fork.job_problem(nested, spec, job) is None
    with monkeypatch.context() as linux:
        linux.setattr(suite_fork, "is_macos", lambda: False)
        linux.setattr(suite_fork, "arch_for", lambda *a: "x86_64")
        why = suite_fork.job_problem(nested, spec, job)
        assert why == "create option --disable-nesting"
    for shape, opts in (
        ("cluster:clients=1", "cluster_create_opts"),
        ("single", "create_opts"),
    ):
        spec = suite_shape.parse(shape, {})
        shared = {**cfg, opts: ["--shmrdma"]}
        assert suite_fork.job_problem(shared, spec, job) is None


def test_a_mac_clones_disks_and_names_its_cpu(tmp_path, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        out = "machdep.cpu.brand_string: Apple M5\nhw.model: Mac17,2\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(vm_fork, "is_macos", lambda: True)
    monkeypatch.setattr(vm_fork.subprocess, "run", run)
    for reflink in ("auto", "never"):
        vm_fork._copy_disk(tmp_path / "a", tmp_path / "b", reflink=reflink)
    assert calls == [["cp", "-c", str(tmp_path / "a"), str(tmp_path / "b")]] * 2
    assert vm_fork._cpu_id() == {
        "machdep.cpu.brand_string": "Apple M5",
        "hw.model": "Mac17,2",
    }

    def stalled(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 10)

    # An OSError sends the queue to ordinary VMs.
    monkeypatch.setattr(vm_fork.subprocess, "run", stalled)
    with pytest.raises(OSError):
        vm_fork._cpu_id()


@pytest.mark.parametrize(
    ("system", "machine", "target"),
    [
        ("Darwin", "x86_64", None),
        ("Darwin", "x86_64", "rocky9"),
    ],
)
def test_intel_mac_queues_use_ordinary_vms(
    tmp_path, monkeypatch, system, machine, target
):
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text("test_1() { true; }\n")
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(suite_fork, "is_macos", lambda: system == "Darwin")
    monkeypatch.delenv("LTVM_FORCE_TCG", raising=False)
    monkeypatch.setattr(
        suite_fork.subprocess, "run", lambda *a, **kw: pytest.fail("ran QEMU")
    )
    cfg = {"fork": True, "lustre_tree": str(tmp_path), "target": target}
    jobs = [Job(id="1", suite="sanity", tests=["1"], state="pending")]
    note = queue_plan.plan_forks(jobs, cfg, check=_probe_host)
    assert note is not None
    assert note.startswith("Skipping mounted templates for this queue")
    assert "accelerator" in note
    assert "fork_group" not in vars(jobs[0])

    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": jobs, "vms": []},
        queue_ops.Ops(cfg, tmp_path),
    )
    q.forks.cache = fork_cache.Cache(tmp_path / "cache")
    assert q.forks.plan() == []
    assert q.scheduler.pending_for("vf1")
    assert not q.forks.cache.root.exists()


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    ("flags", "host_problem", "enabled", "eligible", "notes"),
    [
        ([], None, True, 1, 1),
        (["--fork"], None, True, 1, 1),
        (["--no-fork", "--fork"], None, False, 0, 0),
        ([], "QEMU lacks the private page reporting patch", True, 0, 1),
    ],
)
def test_queue_dry_run_reports_one_fallback_note(
    tmp_path, monkeypatch, capsys, flags, host_problem, enabled, eligible, notes
):
    from tests.test_parser_coverage import ltvm

    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text(
        'test_1() {\n\ttrue\n}\nrun_test 1 "regular test"\n'
    )
    checks = []

    def probe():
        checks.append(True)
        return host_problem

    monkeypatch.setattr(suite_fork, "host_problem", probe)
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "sanity",
            "sanity:mds1_HOST=external",
            "--lustre-tree",
            str(tmp_path),
            "--dry-run",
            "--json",
            *flags,
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert plan["config"]["fork"] is enabled
    assert len(plan["jobs"]) == 2
    assert sum("fork_group" in job for job in plan["jobs"]) == eligible
    assert captured.err.count("Skipping mounted templates") == notes
    if host_problem:
        assert all("fork_reason" not in job for job in plan["jobs"])
    assert len(checks) == int(enabled)


@pytest.mark.parametrize(
    ("saved", "flags", "enabled", "checks"),
    [
        ({}, [], False, 0),
        ({"fork": False}, ["--fork"], False, 0),
        ({"fork": True}, [], True, 1),
        ({"fork": True}, ["--no-fork"], False, 0),
    ],
)
def test_resume_keeps_the_saved_fork_setting(
    tmp_path, monkeypatch, saved, flags, enabled, checks
):
    from tests.test_parser_coverage import ltvm

    job = (
        {"state": "pending", "fork_group": "old"}
        if saved.get("fork")
        else {"state": "pending"}
    )
    (tmp_path / queue_base.STATE).write_text(
        json.dumps({"config": saved, "jobs": [job]})
    )
    calls = []

    def probe():
        calls.append(True)
        return "KVM is unavailable"

    def run(queue, held):
        assert bool(queue.cfg.get("fork")) is enabled
        assert "fork_group" not in vars(queue.jobs()[0])
        return 0

    monkeypatch.setattr(suite_fork, "host_problem", probe)
    monkeypatch.setattr(queue_command, "prepare_resume", lambda queue: None)
    monkeypatch.setattr(queue_command, "_run", run)
    args = ltvm.build_parser().parse_args(
        ["suite", "queue", "--resume", str(tmp_path), *flags]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    assert len(calls) == checks


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("env", [[], ["FAILURE_MODE=HARD"]])
@pytest.mark.parametrize("suite", ["sanity", "conf-sanity", "a-new-suite"])
@pytest.mark.parametrize("kind", ["single", "cluster"])
def test_any_suite_can_fork(kind, suite, env):
    job = Job(id="1", suite=suite, tests=None, env=env)
    assert suite_fork.job_problem({}, {"kind": kind}, job) is None


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    ("tests", "forks"), [(["5b"], True), (["5b", "5c"], False), (None, False)]
)
def test_a_subtest_that_fails_on_a_fork_keeps_its_job_ordinary(tests, forks):
    job = Job(id="1", suite="replay-vbr", tests=tests)
    problem = suite_fork.job_problem({}, {"kind": "single"}, job)
    assert (problem is None) == forks


@pytest.mark.usefixtures("x86_host")
def test_failover_pairs_can_fork():
    spec = suite_shape.parse("cluster:failover=mds+oss", {})
    job = Job(id="1", suite="mmp", shape="fo", state="pending")
    cfg = {"fork": True, "shapes": {"fo": spec}}
    assert queue_plan.plan_forks([job], cfg, check=lambda: None) is None
    assert job.fork_group


@pytest.mark.usefixtures("x86_host")
def test_clusters_and_shared_memory_need_a_fork_network(monkeypatch):
    monkeypatch.setattr(fork_net, "problem", lambda: "install gcc")
    kinds = ("single", "cluster", "single:rdma=1")
    jobs = [
        Job(id="1", suite="sanity", tests=["1"], shape=kind, state="pending")
        for kind in kinds
    ]
    shapes = {kind: suite_shape.parse(kind, {}) for kind in kinds}
    cfg = {"fork": True, "shapes": shapes}
    note = queue_plan.plan_forks(jobs, cfg, check=lambda: None)
    assert "2 of 3 jobs (no fork network: install gcc)" in note
    assert [bool(job.fork_group) for job in jobs] == [True, False, False]


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("env", ["mds_HOST=external", "OST1_HOST=external"])
def test_shared_network_environment_is_ineligible(env):
    job = Job(id="1", suite="sanity", tests=["1"], env=[env])
    assert (
        suite_fork.job_problem({}, {"kind": "single"}, job)
        == "shared network settings"
    )


@pytest.mark.parametrize(
    ("spec", "opts"), [({"ost_pi": "type1"}, []), ({}, ["--nvme=1G"])]
)
def test_nvme_shapes_are_ineligible(spec, opts):
    job = Job(id="1", suite="sanity", tests=["1"])
    assert suite_fork.job_problem(
        {"create_opts": opts}, {"kind": "single", **spec}, job
    )


_FAILOVER = "cluster:mgs=separate,failover=mds"


@pytest.fixture
def whpx_plan(tmp_path, monkeypatch):
    """Plans one job of a kind for a site default backend, on a host whose
    own QEMU can fork."""
    monkeypatch.delenv("LTVM_FORK_SOURCE_NODES", raising=False)
    monkeypatch.delenv("LTVM_FORK_SOURCE_RAM", raising=False)

    def plan(kind, backend, **cfg):
        monkeypatch.setenv("LTVM_BACKEND", backend)
        shape = suite_shape.parse(kind, {})
        cfg = {
            "fork": True,
            "lustre_tree": str(tmp_path),
            "shapes": {kind: shape},
            **cfg,
        }
        job = Job(
            id="1",
            suite="sanity",
            tests=["1"],
            state="pending",
            est=1,
            shape=kind,
        )
        note = queue_plan.plan_forks([job], cfg, check=lambda: None)
        return cfg, job, note

    return plan


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("kind", ["single", "cluster", _FAILOVER])
@pytest.mark.parametrize("timewarp", [False, True])
def test_whpx_machines_are_never_planned_as_forks(whpx_plan, kind, timewarp):
    _cfg, job, note = whpx_plan(kind, "", timewarp=timewarp)
    assert "fork_group" in vars(job) and note is None

    _cfg, job, note = whpx_plan(kind, "whpx", timewarp=timewarp)
    assert "fork_group" not in vars(job)
    assert job.fork_reason == "the WHPX backend"
    assert "the WHPX backend" in note

    key = "create_opts" if kind == "single" else "cluster_create_opts"
    for opts in (["--backend", "whpx"], ["--backend=whpx"]):
        _cfg, job, _note = whpx_plan(kind, "", timewarp=timewarp, **{key: opts})
        assert job.fork_reason == "the WHPX backend"


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    ("kind", "timewarp", "base"),
    [
        ("single", False, False),
        ("single", False, True),
        ("single", True, False),
        ("cluster", False, False),
        ("cluster", True, False),
        (_FAILOVER, False, False),
    ],
)
def test_a_queue_planned_before_whpx_became_the_default_does_not_fork(
    tmp_path, monkeypatch, whpx_plan, kind, timewarp, base
):
    from tests.test_suite_queue import FakeOps, _queue

    cfg, job, _note = whpx_plan(kind, "", timewarp=timewarp)
    group = job.fork_group
    if base:
        job.fork_base = True
    monkeypatch.setenv("LTVM_BACKEND", "whpx")

    q = _queue(tmp_path, [job], FakeOps({}), **cfg)
    q.forks.cache = fork_cache.Cache(tmp_path / "cache")
    with pytest.raises(RuntimeError, match="the WHPX backend"):
        q.forks.template_inputs(job)

    # A template made while the default was native is still ready.
    key = {"shape": kind}
    digest = vm_fork.template_id(key)
    template = vm_fork.Template(tmp_path / "t", [], [512], 1, key)
    monkeypatch.setattr(
        template, "launch", lambda *a, **kw: pytest.fail("launched a fork")
    )
    q.forks.ready[group] = digest
    q.forks.templates[digest] = template
    q.forks.leases[digest] = open(os.devnull)
    monkeypatch.setattr(q.machines, "gate", lambda *args: None)
    monkeypatch.setattr(q.machines, "tear_down", lambda *args: True)
    assert q.machines.bring_up_fork("tt-1", 1, job) is False

    assert q.forks.plan() == []
    assert "fork_group" not in vars(job) and job.fork_fallback


def test_a_whpx_vm_is_never_launched_as_a_fork(tmp_path, monkeypatch):
    vm = VMInfo("vf1", "10.77.0.15", backend="whpx")
    template = vm_fork.Template(tmp_path, [vm], [512], 1, {})
    # _identify sets the guest's clock, _grow_disks its shape's disk size.
    for step in ("_quiesce", "_identify", "_grow_disks"):
        monkeypatch.setattr(
            vm_fork, step, lambda vm: pytest.fail("ran the fork guest code")
        )
    with pytest.raises(ValueError, match="WHPX VM cannot be forked"):
        template.launch("vf1", "suite-queue:/q", 1)
    with pytest.raises(ValueError, match="WHPX VM cannot be forked"):
        layout = vm_fork.Layout(1, 2, 5 << 30)
        template.launch("vf1", "suite-queue:/q", 1, layout=layout)
    with pytest.raises(ValueError, match="WHPX VM cannot be forked"):
        vm_fork.freeze([vm], tmp_path, tmp_path, {}, "", 0, None, {})


@pytest.mark.parametrize("network", ["", "/s/.fn-1/s"])
@pytest.mark.parametrize("budget", [0, 512])
def test_a_whpx_vm_with_a_forks_record_does_not_start(
    monkeypatch, capsys, network, budget
):
    """`ltvm start` boots a stopped fork again, on its private network."""
    vm = VMInfo(
        "vf1",
        "10.77.0.100",
        backend="whpx",
        fork_ram="/t/guest.ram",
        fork_mb=budget,
        fork_network=network,
    )
    monkeypatch.setattr(Path, "exists", lambda path: True)
    monkeypatch.setattr("ltvm_pkg.image_store.check_backing", lambda vm: None)
    monkeypatch.setattr("ltvm_pkg.kernel_store.check_kernel", lambda vm: None)
    monkeypatch.setattr(vm_launch, "is_macos", lambda: False)
    monkeypatch.setattr(whpx, "host_problem", lambda: None)
    monkeypatch.setattr(whpx, "ensure_qemu", lambda: None)
    monkeypatch.setattr(
        fork_net, "rejoin", lambda path: pytest.fail("joined a fork network")
    )
    monkeypatch.setattr(
        whpx, "start", lambda *a, **kw: pytest.fail("started QEMU")
    )
    for incoming in (False, True):
        with pytest.raises(SystemExit):
            vm_launch.launch_qemu(vm, incoming=incoming)
        assert "a WHPX VM cannot be a fork" in capsys.readouterr().err
    assert vm.fork_mb == budget


@pytest.mark.usefixtures("x86_host")
def test_timewarp_jobs_can_fork_but_snapshots_cannot(monkeypatch):
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "x86_64")
    spec, job = {"kind": "single"}, Job(id="1", suite="sanity", tests=["1"])
    cfg = {"timewarp": True}
    assert suite_fork.job_problem(cfg, spec, job) is None
    cfg["snapshots"] = True
    assert suite_fork.job_problem(cfg, spec, job) == "per-VM snapshots"


def test_staging_identity_matches_a_symlinked_tree(tmp_path, monkeypatch):
    tree = tmp_path / "real"
    tree.mkdir()
    symlink = tmp_path / "link"
    symlink.symlink_to(tree)
    image = tree / "image"
    kernel = tree / "kernel"
    image.touch()
    kernel.touch()
    suite_fork.staging_path(
        tree, suite_fork.DEFAULT_TARGET, arch="x86_64", kernel="real"
    ).mkdir(parents=True)
    monkeypatch.setattr(
        suite_fork,
        "resolve_os_artifacts",
        lambda *a, **kw: type(
            "Artifacts",
            (),
            {
                "image": image,
                "kernel": kernel,
                "arch": "x86_64",
            },
        )(),
    )
    monkeypatch.setattr(
        suite_fork, "qemu_binary_for_arch", lambda arch: str(image)
    )
    monkeypatch.setattr(
        "ltvm_pkg.lustre_deploy.staging_is_fresh", lambda *a, **kw: True
    )
    monkeypatch.setattr(
        suite_fork.staging_sources, "needs_refresh", lambda *a: False
    )
    spec, job = {"kind": "single"}, Job(id="1", suite="sanity")
    cfg = {"lustre_tree": str(tree)}
    real = suite_fork.inputs(cfg, spec, job, [], [])
    # Jobs share a template whatever suite they run, but not a mount.
    other = Job(id="1", suite="sanityn")
    assert real == suite_fork.inputs(cfg, {**spec, "slow": 1}, other, [], [])
    for change in (
        suite_fork.inputs(
            cfg, spec, Job(id="1", suite="sanity", env=["A=1"]), [], []
        ),
        suite_fork.inputs({**cfg, "short_timeouts": True}, spec, job, [], []),
        suite_fork.inputs({**cfg, "real_nids": True}, spec, job, [], []),
        suite_fork.inputs(cfg, spec, job, ["--disk", "5G"], []),
    ):
        assert real != change
    linked = suite_fork.inputs({"lustre_tree": str(symlink)}, spec, job, [], [])
    assert linked["staging"] == real["staging"]
    assert not suite_fork.stale(real)


@pytest.mark.parametrize(
    ("warm", "jobs", "builds"), [(False, 1, 1), (True, 1, 0), (False, 2, 1)]
)
def test_template_plan_includes_the_only_job(
    tmp_path, monkeypatch, warm, jobs, builds
):
    cfg = {"fork": True}
    pending = [
        Job.from_dict(
            {"id": str(i), "state": "pending", "fork_group": "sanity"}
        )
        for i in range(jobs)
    ]
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": pending},
        queue_ops.Ops(cfg, tmp_path),
    )
    borrowed = []

    def borrow(group, key):
        borrowed.append(group)
        return warm

    monkeypatch.setattr(
        q.forks, "template_inputs", lambda job, checked=None: {}
    )
    monkeypatch.setattr(q.forks, "borrow", borrow)
    monkeypatch.setattr(q.forks.cache, "expire", lambda: None)
    assert len(q.forks.plan()) == builds
    assert borrowed == ["sanity"]


def test_queue_builds_distinct_templates_in_parallel(tmp_path, monkeypatch):
    from tests.test_suite_queue import FakeOps, _job, _queue

    jobs = [_job(group, ["1"], 60) for group in ("sanity", "replay")]
    for job in jobs:
        job.fork_group = job.id
    q = _queue(tmp_path, jobs, FakeOps({}), fork=True, max_vms=2)
    barrier = threading.Barrier(2)
    launches = []

    def prepare(group, task, name):
        assert not q.scheduler.pending_for("vf1")
        barrier.wait(3)
        with q.lock:
            q.forks.ready[group] = group
            q.forks.building.remove(group)

    def launch(vm, job):
        launches.append(job.id)
        job.state = "done"
        return queue_base.Outcome("pass", False)

    def fork(vm, idx, job):
        assert job.fork_group in q.forks.ready
        return True

    monkeypatch.setattr(
        q.forks, "plan", lambda **kw: [(j.fork_group, j, {}) for j in jobs]
    )
    monkeypatch.setattr(q.machines, "prepare_fork", prepare)
    monkeypatch.setattr(q.machines, "bring_up_fork", fork)
    monkeypatch.setattr(
        q.machines, "bring_up", lambda *args: pytest.fail("ordinary start")
    )
    monkeypatch.setattr(q.attempts, "launch", launch)
    monkeypatch.setattr(q.machines, "tear_down", lambda *args: True)
    q.run()
    assert sorted(launches) == ["replay", "sanity"]


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    "mode", ["fork", "ordinary", "build-fails", "clone-fails"]
)
def test_resource_dispatch_admits_template_then_reserves_worker(
    tmp_path,
    monkeypatch,
    mode,
):
    from tests.test_suite_queue import FakeOps, _job, _pass, _queue

    job = _job("sanity", ["1"], 60)
    ops = FakeOps({"sanity": [_pass(["1"])]})
    q = _queue(
        tmp_path,
        [job],
        ops,
        fork=mode != "ordinary",
        resource_target=85,
        max_vms=1,
        lustre_tree=str(tmp_path),
    )
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text("test_1() { true; }\n")
    queue_plan.plan_forks([job], q.cfg, check=lambda: None)
    q.forks.cache = fork_cache.Cache(tmp_path / "cache")
    q.disk = queue_watch.DiskWatch(q, 0)
    forecast_kinds = []
    monkeypatch.setattr(
        q.disk.history,
        "forecast",
        lambda *a, kind: forecast_kinds.append(kind) or {},
    )
    monkeypatch.setattr(
        suite_schedule,
        "host",
        lambda target, owner, disk, caps: suite_schedule.Host(
            2000, 10, 24, disk, caps
        ),
    )
    key = {"shape": "single"}
    digest = vm_fork.template_id(key)
    monkeypatch.setattr(q.forks, "template_inputs", lambda j, checked=None: key)

    def build(name, entry, _key):
        assert q.scheduler.allocations[name][0] is entry
        assert q.scheduler.scheduled_job(entry, active=name).demand.mem > 512
        assert q.scheduler.resource_key(entry, name)[2] == "template"
        assert entry.state == "pending"
        assert not q.scheduler.select_job()
        if mode == "build-fails":
            return False
        path = q.forks.cache.root / digest
        path.mkdir(parents=True)
        (path / vm_fork.MANIFEST).write_text(
            json.dumps(
                {
                    "key": key,
                    "sources": [],
                    "budgets": [512],
                    "seconds": 1,
                    "cluster": None,
                }
            )
        )
        return True

    def fork(template, name, owner, wait, **kwargs):
        assert job.state == "assigned"
        assert q.scheduler.allocations[name][0] is job
        assert q.scheduler.scheduled_job(job, active=name).demand.mem == 512
        assert q.scheduler.resource_key(job, name)[2] == "fork"
        if mode == "clone-fails":
            raise RuntimeError("restore failed")
        ops.vms.add(name)
        return [VMInfo(name, "10.77.0.15", fork_mb=512)]

    monkeypatch.setattr(q.machines, "_prepare_fork", build)
    monkeypatch.setattr(
        q.machines, "check_fork_mount", lambda *args: "export MOUNT=yes\n"
    )
    monkeypatch.setattr(vm_fork.Template, "launch", fork)
    q.run()
    q.forks.close()
    assert job.state == "done"
    fallback = mode.endswith("fails")
    assert bool(job.fork_fallback) == fallback
    assert ("fork_group" in vars(job)) == (mode == "fork")
    assert job.attempts[0]["start"]["from"] == (
        "fork" if mode == "fork" else "format"
    )
    assert sum(what == "create" for what, _ in ops.calls) == (mode != "fork")
    assert "ordinary" in forecast_kinds
    assert ("fork" in forecast_kinds) == (mode in {"fork", "clone-fails"})
    if fallback:
        log = (tmp_path / "queue.log").read_text()
        assert (
            log.count(
                "using ordinary VMs"
                if mode == "build-fails"
                else "requeueing on an ordinary VM"
            )
            == 1
        )
    assert not q.scheduler.allocations


def test_cluster_template_releases_create_lock_after_nodes_start(
    tmp_path, monkeypatch
):
    cfg = {"prefix": "vf1", "max_vms": 1}
    job = Job.from_dict(
        {
            "id": "sanity",
            "suite": "sanity",
            "state": "pending",
            "fork_group": "sanity",
            "shape": "cluster",
        }
    )
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [job], "vms": []},
        queue_ops.Ops(cfg, tmp_path),
    )
    nodes = q.ops.nodes("vf1-t1", "cluster")
    checks = iter([True, False])

    class Builder:
        def wait(self, timeout):
            assert q.machines.cluster_create.locked() == next(checks)
            if q.machines.cluster_create.locked():
                raise subprocess.TimeoutExpired("builder", timeout)
            return 0

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: Builder())
    monkeypatch.setattr(
        q.ops, "_infos", lambda *a: [VMInfo(n, "") for n in nodes]
    )
    monkeypatch.setattr(qemu_run, "is_running", lambda vm: True)
    assert q.machines._prepare_fork("vf1-t1", job, {})


def test_cancelled_template_does_not_wait_for_the_helper(tmp_path, monkeypatch):
    cfg = {"prefix": "vf1", "max_vms": 1}
    job = Job.from_dict(
        {
            "id": "sanity",
            "suite": "sanity",
            "state": "pending",
            "fork_group": "sanity",
        }
    )
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [job], "vms": []},
        queue_ops.Ops(cfg, tmp_path),
    )
    wait_started = threading.Event()
    child = []

    def popen(*args, pass_fds, **kwargs):
        reader = os.dup(pass_fds[0])

        class Builder:
            def wait(self, timeout):
                wait_started.set()
                raise subprocess.TimeoutExpired("builder", timeout)

        child.append(reader)
        return Builder()

    monkeypatch.setattr(subprocess, "Popen", popen)
    worker = threading.Thread(
        target=q.machines._prepare_fork, args=("vf1-t1", job, {}), daemon=True
    )
    worker.start()
    try:
        assert wait_started.wait(3)
        with q.lock:
            job.state = "done"
        worker.join(1)
        assert not worker.is_alive()
        assert os.read(child[0], 1) == b""
    finally:
        for fd in child:
            os.close(fd)


def test_template_with_no_pending_job_never_takes_admission(
    tmp_path, monkeypatch
):
    cfg = {"prefix": "vf1", "max_vms": 1}
    job = Job.from_dict(
        {
            "id": "sanity",
            "suite": "sanity",
            "state": "done",
            "fork_group": "sanity",
        }
    )
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [job], "vms": []},
        queue_ops.Ops(cfg, tmp_path),
    )
    monkeypatch.setattr(
        q.machines, "gate", lambda *args: pytest.fail("admitted a source")
    )
    q.machines.prepare_fork("sanity", (1, job, {}), "vf1-t1")
    assert not q.state["vms"]


def test_cache_keeps_template_across_queues_and_expires_changed_build(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path / "sockets")
    vm_state.SOCKETS.mkdir()
    build = tmp_path / "build"
    build.write_bytes(b"old")
    key = {name: vm_fork.file_id(build) for name in ("kernel", "image", "qemu")}
    key["staging"] = None
    key["host"] = vm_fork.host_inputs()
    digest = vm_fork.template_id(key)
    cache = fork_cache.Cache(tmp_path / "cache")
    directory = cache.root / digest
    directory.mkdir(parents=True)
    (directory / vm_fork.MANIFEST).write_text(
        json.dumps(
            dict(key=key, cluster=None, sources=[], budgets=[], seconds=1)
        )
    )

    queue = suite_queue.Queue(
        tmp_path, {"config": {}, "jobs": []}, queue_ops.Ops({}, tmp_path)
    )
    queue.forks.cache = cache
    assert queue.forks.borrow("sanity", key)
    saved = queue.forks.templates[digest]
    saved.references = 1
    queue.forks.release(digest)
    assert saved.references == 0
    queue.forks.close()

    cache.expire()
    borrowed = cache.borrow(digest)
    assert borrowed is not None
    build.write_bytes(b"new build")
    cache.expire()
    assert directory.exists()
    borrowed[1].close()

    worker = VMInfo("vf1", "10.77.0.15", fork_ram=str(directory / "ram"))
    worker.save()
    cache.expire()
    assert directory.exists()
    worker.info_path.unlink()
    cache.expire()
    assert not directory.exists()


def test_cache_uses_direct_link_when_the_original_can_be_linked(tmp_path):
    original = tmp_path / "image.ext4"
    original.touch()
    template = tmp_path / "cache" / "template"
    template.mkdir(parents=True)
    base = template / "base1.ext4"

    vm_fork._freeze_base(str(original), base)

    assert original.samefile(base)
    assert not (template.parent / "bases").exists()


@pytest.mark.usefixtures("portable_copy")
def test_cache_copies_a_base_once_when_the_original_cannot_be_linked(
    tmp_path, monkeypatch
):
    import errno
    import os
    import shutil
    from pathlib import Path

    image = tmp_path / "original"
    image.write_bytes(b"base image")
    cache = fork_cache.Cache(tmp_path / "cache")
    link = os.link

    def protected_link(src, dst):
        if Path(src) == image:
            raise PermissionError(errno.EPERM, "protected hardlink")
        link(src, dst)

    monkeypatch.setattr(os, "link", protected_link)
    first, second = (cache.root / key for key in ("first", "second"))
    for template in (first, second):
        template.mkdir(parents=True)
        vm_fork._freeze_base(str(image), template / "base1.ext4")

    copies = list((cache.root / "bases").glob("[0-9a-f]*"))
    assert len(copies) == 1
    for template in (first, second):
        assert (template / "base1.ext4").samefile(copies[0])
        shutil.rmtree(template)
        cache.expire()
        assert copies[0].exists() == (template == first)
    assert image.read_bytes() == b"base image"


def test_cache_reclaims_the_oldest_template_without_a_worker(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path / "sockets")
    vm_state.SOCKETS.mkdir()
    cache = fork_cache.Cache(tmp_path / "cache")
    paths = [cache.root / (str(i) * 64) for i in (1, 2, 3)]
    for i, path in enumerate(paths):
        path.mkdir(parents=True)
        (path / vm_fork.RAM).write_bytes(b"a" * 4096)
        os.utime(path, (i + 1, i + 1))
    monkeypatch.setenv("LTVM_FORK_CACHE_LIMIT", "8K")
    worker = cache.lock(paths[0].name, fork_cache.fcntl.LOCK_SH)
    assert worker is not None
    with worker:
        assert set(cache.reclaimable()) == {p / vm_fork.RAM for p in paths[1:]}
        assert cache.trim() >= 4096
        assert paths[0].exists() and paths[2].exists()
        assert not paths[1].exists()
    assert cache.trim(reclaim=1) >= 4096
    assert not paths[0].exists()
    assert paths[2].exists()


def test_assigned_forks_retry_when_their_shared_template_is_evicted(tmp_path):
    from tests.test_suite_queue import FakeOps, _job, _queue

    first = _job("sanity", ["1"], 50)
    second = _job("sanity", ["2"], 40)
    q = _queue(
        tmp_path, [first, second], FakeOps({}), fork=True, resource_target=85
    )
    q.forks.cache = fork_cache.Cache(tmp_path / "cache")
    key = {"shape": "single"}
    digest = vm_fork.template_id(key)
    q.forks.ready["shared"] = digest
    q.forks.templates[digest] = vm_fork.Template(
        q.forks.cache.root / digest, [], [512], 1, key
    )
    for idx, job in enumerate((first, second), 1):
        job.fork_group = "shared"
        q.scheduler.reserve_job(f"tt-{idx}", job)

    assert q.machines.bring_up_fork("tt-1", 1, first) is None
    assert q.machines.bring_up_fork("tt-2", 2, second) is None
    assert "shared" in q.forks.pending
    assert not q.forks.ready
    assert q.forks.templates[digest].references == 0


def test_detached_builder_accepts_dynamic_queue_config(tmp_path, monkeypatch):
    import io
    import sys

    request = {
        "queue": str(tmp_path),
        "config": {"fork": True, "resource_target": 85},
        "cache": str(tmp_path / "cache"),
        "name": "vf1",
        "job": {"suite": "sanity"},
        "key": {},
    }
    built = []
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    monkeypatch.setattr(queue_ops.Ops, "_infos", lambda *args: [])
    monkeypatch.setattr(
        queue_forks.Forks,
        "build_template",
        lambda self, name, *args: built.append(name),
    )
    reader, writer = os.pipe()
    try:
        assert queue_forks.fork_builder(reader) == 0
    finally:
        os.close(writer)
    assert built == ["vf1"]


@pytest.fixture
def socket_dir():
    """A directory short enough for a Unix socket path: pytest's own is
    too long on macOS, where the limit is 104 bytes."""
    if not shmrdma._compiler():
        pytest.skip("needs a C compiler, for forknet")
    with tempfile.TemporaryDirectory(prefix="ltvm-", dir="/tmp") as d:
        yield Path(d)


def test_private_cluster_segments_forward_only_to_their_members(
    socket_dir, monkeypatch
):
    monkeypatch.setattr(fork_net, "SOCKETS", socket_dir)
    packet = (64).to_bytes(4, "big") + bytes(range(64))
    with fork_net.network() as first, fork_net.network() as second:
        with (
            socket.socket(socket.AF_UNIX) as a,
            socket.socket(socket.AF_UNIX) as b,
            socket.socket(socket.AF_UNIX) as c,
        ):
            a.connect(str(first))
            b.connect(str(first))
            c.connect(str(second))
            a.settimeout(2)
            b.settimeout(2)
            c.settimeout(0.05)
            # B sending first also confirms the server accepted both peers.
            b.sendall(packet)
            assert a.makefile("rb").read(len(packet)) == packet
            a.sendall(packet)
            assert b.makefile("rb").read(len(packet)) == packet
            with pytest.raises(TimeoutError):
                c.recv(1)
    for _ in range(100):
        if not first.exists() and not second.exists():
            break
        time.sleep(0.05)
    assert not first.exists()
    assert not second.exists()


def test_a_stopped_cluster_gets_its_segment_back(socket_dir, monkeypatch):
    monkeypatch.setattr(fork_net, "SOCKETS", socket_dir)
    packet = (64).to_bytes(4, "big") + bytes(range(64))

    def gone():
        for _ in range(100):
            if not lan.exists():
                return True
            time.sleep(0.05)
        return False

    with fork_net.network() as lan:
        pass
    assert gone()
    with (
        socket.socket(socket.AF_UNIX) as a,
        socket.socket(socket.AF_UNIX) as b,
    ):
        with fork_net.rejoin(lan) as path:
            assert path == lan
            a.connect(str(lan))
        # The next node to start joins the first.
        with fork_net.rejoin(lan):
            b.connect(str(lan))
        # A frame sent before the segment has accepted both is lost.
        time.sleep(0.2)
        a.settimeout(5)
        b.sendall(packet)
        assert a.makefile("rb").read(len(packet)) == packet
    assert gone()


def test_a_segment_found_ending_stays_for_the_node_that_starts(
    socket_dir, monkeypatch
):
    monkeypatch.setattr(fork_net, "SOCKETS", socket_dir)
    with fork_net.network() as lan:
        pass
    # Its launcher just let go, so it still answers but is about to end.
    with fork_net.rejoin(lan):
        time.sleep(1)  # twice forknet.c's LINGER_NS
        with socket.socket(socket.AF_UNIX) as node:
            node.connect(str(lan))


@pytest.mark.skipif(not shutil.which("cc"), reason="builds shmrdmad")
def test_a_shared_segment_has_a_daemon_that_ends_with_it(
    socket_dir, monkeypatch, tmp_path
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(fork_net, "SOCKETS", socket_dir)
    with (
        fork_net.network(shared=True) as first,
        fork_net.network(shared=True) as second,
    ):
        daemons = [shmrdma.fork_daemon(path) for path in (first, second)]
        pids = [d.pid() for d in daemons]
        assert all(pids)
        assert pids[0] != pids[1]
        node = VMInfo(
            "t-c1",
            "",
            fork_ram="/t/t-c1/guest.ram",
            fork_network=str(first),
            shmrdma="auto",
        )
        assert shmrdma.daemon_for(node).pid() == pids[0]
        # A node that starts later uses the daemon the others have.
        with fork_net.rejoin(first, shared=True):
            assert daemons[0].pid() == pids[0]
    for _ in range(100):
        if not first.parent.exists() and not second.parent.exists():
            break
        time.sleep(0.05)
    assert not first.parent.exists()
    assert not any(d.pid() for d in daemons)


@pytest.mark.skipif(not shutil.which("cc"), reason="builds shmrdmad")
def test_a_single_fork_has_a_daemon_that_ends_with_its_qemu(
    socket_dir, monkeypatch, tmp_path
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(vm_state, "SOCKETS", socket_dir)
    vm = VMInfo("w1", "10.77.0.15", fork_ram="/t/tpl/guest.ram", shmrdma="auto")
    daemon = shmrdma.daemon_for(vm)
    # A host crash leaves the directory of a network that runs no more.
    vm.fork_lan.parent.mkdir()
    vm.fork_lan.touch()
    pids = []
    for _start in range(2):
        fds: list[int] = []
        with vm_launch._fork_lan(vm, True, fds):
            pids.append(daemon.pid())
        # QEMU's copy holds it, whatever becomes of the launcher.
        time.sleep(1)  # twice forknet.c's LINGER_NS
        assert daemon.pid() == pids[-1] is not None
        # Started again at once, it waits for the old one's end.
        os.close(fds.pop())
    assert pids[0] != pids[1]
    fork_net._wait_ended(vm.fork_lan.parent)
    assert not vm.fork_lan.parent.exists()


def test_a_single_fork_has_the_addresses_and_macs_of_its_template(tmp_path):
    nics = [NicSpec.parse("shmnet"), NicSpec.parse("shmrdma")]
    ips, _ip6s = fork_net.nic_addresses("10.77.0.15", 2)
    assert ips == ["10.79.0.1", "10.79.0.2"]
    source = VMInfo("tpl", "10.77.0.15", nics=nics, nic_ips=ips, mac="02:01")
    (tmp_path / "tpl").mkdir()
    (tmp_path / "tpl" / vm_fork.ROOT).touch()
    template = vm_fork.Template(tmp_path, [source], [1536], 1, {})
    fork = template._worker(source, "w1", "me", None, 1536)
    assert fork.mac == source.mac
    macs = [(i, mac) for i, _n, _t, mac in source.extra_nics()]
    assert [(i, mac) for i, _n, _t, mac in fork.extra_nics()] == macs
    assert [i for i, _mac in macs] == [1, 2]


def test_nodes_of_a_fork_have_different_extra_addresses():
    seen = [
        address
        for node in range(100, 112)
        for address in fork_net.nic_addresses(f"10.77.0.{node}", 8)[0]
    ]
    assert len(set(seen)) == 96
    with pytest.raises(ValueError, match="no addresses"):
        fork_net.nic_addresses("10.77.0.100", 9)


@pytest.mark.parametrize(
    ("opts", "why"),
    [
        (["--shmrdma"], None),
        (["--shmrdma=auto", "--no-pin"], None),
        (["--nic", "shmnet"], None),
        (["--nic=shmrdma:net=o2ib0", "--nic=shmrdma:net=o2ib0"], None),
        (["--shmrdma=/run/own.sock"], "--shmrdma=/run/own.sock"),
        (["--nic", "tcp"], "--nic"),
        (["--nic=shmnet:socket=/run/own.sock"], "--nic=shmnet:socket"),
        (["--nic=shmnet:subnet=192.0.2.0/24"], "--nic=shmnet:subnet"),
    ],
)
@pytest.mark.usefixtures("x86_host")
def test_guests_on_the_shared_memory_switch_can_fork(opts, why):
    job = Job(id="1", suite="sanity")
    for shape in ("cluster:clients=1", "single"):
        spec = suite_shape.parse(shape, {})
        cfg = {"cluster_create_opts": opts, "create_opts": opts}
        problem = suite_fork.job_problem(cfg, spec, job)
        assert problem is None if why is None else why in problem


def test_a_loaded_template_has_its_nics(tmp_path):
    source = VMInfo("t-c1", "10.77.0.101", nics=[NicSpec.parse("shmnet")])
    (tmp_path / vm_fork.MANIFEST).write_text(
        json.dumps(
            {
                "sources": [asdict(source)],
                "budgets": [1536],
                "seconds": 1,
                "key": {},
                "cluster": None,
            }
        )
    )
    assert vm_fork.Template.load(tmp_path).sources == [source]


def _fork_with_nics():
    vm = VMInfo(
        "vf1-c1",
        "10.77.0.101",
        fork_ram="/t/t1-c1/guest.ram",
        fork_network="/n/s",
        fork_hostname="t1-c1",
        nics=[NicSpec.parse("shmrdma:net=o2ib1"), NicSpec.parse("shmnet")],
    )
    vm.nic_ips, vm.nic_ip6s = fork_net.nic_addresses(vm.ip, 2)
    return vm


def test_a_fork_has_each_nic_where_its_template_had_it():
    vm = _fork_with_nics()
    template = replace(vm, name="t1-c1", fork_hostname="")
    assert [(i, mac) for i, _n, _t, mac in vm.extra_nics()] == [
        (i, mac) for i, _n, _t, mac in template.extra_nics()
    ]
    assert [i for i, *_ in vm.extra_nics()] == [2, 3]
    assert shmlink.link_of(vm, "eth2").ip == vm.nic_ips[0]


@needs_bash4
def test_the_guest_finds_each_nic_where_the_fork_has_it():
    vm = _fork_with_nics()

    def lnet(node):
        return subprocess.run(
            ["bash", "targets/common/setup-lnet-config.sh", "--stdin"],
            input=nic_cmdline.fork_nics(node),
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    assert 'networks="o2ib1(eth2),tcp0(eth3)"' in lnet(vm)
    assert 'networks="o2ib0(eth1),o2ib1(eth2)"' in lnet(
        replace(vm, shmrdma="auto")
    )
    assert 'networks="tcp0(eth1)"' in lnet(replace(vm, nics=[]))


def test_a_new_segment_waits_for_the_old_one_to_clean_up(
    socket_dir, monkeypatch
):
    monkeypatch.setattr(fork_net, "SOCKETS", socket_dir)
    lan = socket_dir / ".fn-old" / "s"
    lan.parent.mkdir()
    old = os.open(lan.parent, os.O_RDONLY)
    fcntl.flock(old, fcntl.LOCK_EX)

    def clean_up():
        lan.parent.rmdir()
        os.close(old)

    timer = threading.Timer(0.5, clean_up)
    timer.start()
    with fork_net.rejoin(lan), socket.socket(socket.AF_UNIX) as node:
        assert not timer.is_alive()
        node.connect(str(lan))


@pytest.mark.parametrize(
    ("ping_was", "multiplier", "behind_s", "order"),
    [
        ("", "", 86400, ["step"]),
        ("5", "", 86400, ["pings", "step"]),
        ("5", "", -3, ["pings"]),
        ("5", "6", 86400, ["step", "pings"]),
        ("5", "6", -3, ["pings"]),
    ],
)
def test_worker_clock_step_outlives_no_export_deadline(
    tmp_path, monkeypatch, ping_was, multiplier, behind_s, order
):
    lustre = tmp_path / "fs/lustre"
    lustre.mkdir(parents=True)
    ping = lustre / "ping_interval"
    ping.write_text("1")
    floor = tmp_path / "module/ptlrpc/parameters/ldlm_enqueue_min"
    floor.parent.mkdir(parents=True)
    limits = {floor: "100\n"}
    if multiplier:
        limits[lustre / "evict_multiplier"] = f"{multiplier}\n"
    for path, value in limits.items():
        path.write_text(value)
    # The parameter this server measures an export's silence with.
    limit = list(limits)[-1]
    done, clocks = [], []

    def note(what):
        done.append((what, limit.read_text()))

    def clock_settime(clock, seconds):
        clocks.append((clock, seconds))
        note("step")

    monkeypatch.setattr(time, "time", lambda: 1000.0)
    monkeypatch.setattr(time, "sleep", lambda s: note("pings"))
    monkeypatch.setattr(time, "clock_settime", clock_settime)
    monkeypatch.setattr(sys, "argv", ["-", str(behind_s * 10**9), ping_was])
    exec(vm_fork._CLOCK.replace("/sys/", f"{tmp_path}/"), {})
    was = limits[limit]
    held = str(max(behind_s, 0) + 1 + int(was)) if ping_was else was
    assert done == [(what, held) for what in order]
    assert clocks == [(time.CLOCK_REALTIME, 1000.0 + behind_s)] * (
        "step" in order
    )
    assert {path: path.read_text() for path in limits} == limits
    assert ping.read_text() == (ping_was or "1")


@pytest.mark.parametrize("behind_s", [86400, -3])
def test_a_clock_step_restarts_statistics_with_an_age(
    tmp_path, monkeypatch, behind_s
):
    # sanity 127a: elapsed_time is wall time since the statistics began,
    # and must stay below the guest's uptime.
    aged = tmp_path / "kernel/debug/lustre/osc/x/stats"
    other = aged.with_name("unstable_stats")
    aged.parent.mkdir(parents=True)
    aged.write_text("snapshot_time 9.0 secs.nsecs\nelapsed_time 5.0 secs\n")
    other.write_text("unstable_pages: 0\n")
    monkeypatch.setattr(time, "clock_settime", lambda clock, now: None)
    monkeypatch.setattr(sys, "argv", ["-", str(behind_s * 10**9), ""])
    exec(vm_fork._CLOCK.replace("/sys/", f"{tmp_path}/"), {})
    assert (aged.read_text() == "clear") == (behind_s > 0)
    assert other.read_text() == "unstable_pages: 0\n"


def test_cluster_fork_nodes_reach_each_other_on_every_address(tmp_path):
    # large-scale 3a: MPI ranks on two clients hung connecting over eth0.
    hosts = tmp_path / "hosts"
    hosts.write_text(
        "127.0.0.1 localhost\n10.77.0.100\tt-srv\n10.77.0.101\tt-c1\n"
        "10.77.0.110\tt-c2\n"
    )
    ip = tmp_path / "ip"
    ip.write_text(
        "#!/bin/sh\n"
        '[ "$1" = route ] && echo "$@" >> "$0.log" && exit\n'
        "echo '2: eth0    inet 10.78.0.101/24 scope global eth0'\n"
    )
    ip.chmod(0o755)
    subprocess.run(
        ["bash", "-c", vm_fork._ROUTES.replace("/etc/hosts", str(hosts))],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        check=True,
    )
    assert (tmp_path / "ip.log").read_text().splitlines() == [
        "route replace 10.78.0.100 via 10.77.0.100 dev eth1",
        "route replace 10.78.0.110 via 10.77.0.110 dev eth1",
    ]


def test_guest_script_is_valid_bash():
    subprocess.run(["bash", "-n"], input=vm_fork._GUEST, text=True, check=True)
    assert vm_fork._CLOCK in vm_fork._GUEST


@pytest.mark.parametrize("failure", ["quiesce", "save", "cancel", "publish"])
def test_failed_save_never_publishes_template(tmp_path, monkeypatch, failure):
    partial, final = tmp_path / "partial", tmp_path / "ready"
    vm = VMInfo("vf1", "10.77.0.15")
    (partial / vm.name).mkdir(parents=True)
    cancelled = threading.Event()
    resumed = []

    def quiesce(vm):
        if failure == "quiesce":
            raise TimeoutError("quiescing timed out")
        return ""

    monkeypatch.setattr(vm_fork, "_quiesce", quiesce)
    monkeypatch.setattr(vm_fork, "_ignore_shared", lambda vm: None)
    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "pause_all", lambda vms: None)
    monkeypatch.setattr(qemu_run, "is_running", lambda vm: True)
    monkeypatch.setattr(
        vm_fork.mem_snapshot_qmp, "resume_all", lambda vms: resumed.extend(vms)
    )
    monkeypatch.setattr(
        vm_fork, "_unquiesce", lambda vm: resumed.append(vm.name)
    )
    monkeypatch.setattr(vm_fork, "_freeze_base", lambda *a: None)
    monkeypatch.setattr(vm_fork, "_freeze_disks", lambda *a: None)
    if failure == "publish":
        final.mkdir()
        (final / "existing").touch()

    def fail(vm, path, **opts):
        path.write_bytes(b"incomplete")
        if failure == "cancel":
            cancelled.set()
        elif failure == "save":
            raise RuntimeError("migration failed")

    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "save_ram", fail)
    error = OSError if failure in {"cancel", "publish"} else RuntimeError
    with pytest.raises(error):
        vm_fork.freeze(
            [vm],
            partial,
            final,
            {},
            "",
            0,
            None,
            {},
            cancelled=cancelled.is_set,
        )
    assert not (final / vm_fork.MANIFEST).exists()
    assert not partial.exists()
    assert resumed == [vm, vm.name]


@pytest.mark.parametrize(
    "layout", [{"ost_pi": "type1"}, {"nvme_sizes": ["1G"]}]
)
def test_fork_rejects_nvme_before_saving_or_launching(tmp_path, layout):
    vm = VMInfo("vf1", "10.77.0.15", **layout)
    partial, final = tmp_path / "partial", tmp_path / "ready"
    partial.mkdir()
    with pytest.raises(ValueError, match="NVMe"):
        vm_fork.freeze([vm], partial, final, {}, "", 0, None, {})
    assert not partial.exists()
    with pytest.raises(ValueError, match="NVMe"):
        vm_fork.Template(tmp_path, [vm], [512], 0, {}).launch("vf2", "owner", 1)


@pytest.mark.usefixtures("portable_copy")
def test_freeze_copies_disks_without_requiring_same_filesystem(
    tmp_path, monkeypatch
):
    for name in ("source", "template"):
        (tmp_path / name).mkdir()
    vm = VMInfo(
        "vf1", "10.77.0.15", ost_disks=1, disk_dir=str(tmp_path / "source")
    )
    monkeypatch.setattr(vm_state, "OVERLAYS", tmp_path / "source")
    monkeypatch.setattr(vm_fork, "_qemu_img", lambda *a: None)
    monkeypatch.setattr(
        type(tmp_path),
        "rename",
        lambda *a: pytest.fail("a source disk cannot be renamed across mounts"),
    )
    vm.overlay_path.write_bytes(b"root")
    vm.disk_paths()[0].write_bytes(b"data")
    dest = tmp_path / "template"
    vm_fork._freeze_disks(vm, dest, dest / "base")
    assert (dest / vm_fork.ROOT).read_bytes() == vm.overlay_path.read_bytes()
    assert (dest / vm_fork._disk(1)).read_bytes() == vm.disk_paths()[
        0
    ].read_bytes()


def test_cluster_freeze_saves_every_node_before_publishing(
    tmp_path, monkeypatch
):
    vms = [
        VMInfo("vf1-srv", "10.77.0.100", image="root"),
        VMInfo("vf1-c1", "10.77.0.101", image="root"),
    ]
    cluster = ClusterInfo(
        "vf1",
        nodes=[
            {"name": vms[0].name, "roles": ["mgs", "mds", "oss"]},
            {"name": vms[1].name, "roles": ["client"]},
        ],
    )
    partial, final = tmp_path / "partial", tmp_path / "ready"
    for vm in vms:
        (partial / vm.name).mkdir(parents=True)
    events = []

    def stop(nodes):
        assert nodes == vms
        assert events.count("quiesce") == 2
        events.append("pause")

    def save(vm, path, **options):
        assert "pause" in events
        assert not final.exists()
        path.write_text(vm.name)
        events.append("save")

    def kill(vm):
        assert events.count("save") == 2
        events.append("kill")

    def disks(vm, path, base):
        assert events.count("save") == 2
        assert "kill" not in events
        assert not final.exists()
        (path / vm_fork.ROOT).touch()

    def quiesce(vm):
        events.append("quiesce")
        return f"fc_name={vm.name}"

    monkeypatch.setattr(vm_fork, "_quiesce", quiesce)
    monkeypatch.setattr(vm_fork, "_ignore_shared", lambda vm: None)
    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "pause_all", stop)
    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "save_ram", save)
    monkeypatch.setattr(vm_fork.qemu_run, "kill_qemu", kill)
    monkeypatch.setattr(vm_fork, "_freeze_disks", disks)
    monkeypatch.setattr(
        vm_fork, "_freeze_base", lambda image, base: base.touch()
    )
    saved = vm_fork.freeze(
        vms, partial, final, {}, "", time.monotonic(), cluster, {}
    )
    assert saved.cluster is not None
    assert [n.name for n in saved.cluster.get_nodes()] == [
        vm.name for vm in vms
    ]
    loaded = vm_fork.Template.load(final)
    assert loaded.sources == vms
    manifest = json.loads((final / vm_fork.MANIFEST).read_text())
    assert manifest["boot_args"] == {
        vm.name: f"fc_name={vm.name}" for vm in vms
    }
    assert all((final / vm.name / vm_fork.STATE).is_file() for vm in vms)


def test_single_worker_keeps_the_inherited_nid(tmp_path, monkeypatch):
    source = VMInfo("vf1-source", "10.77.0.15", mac="02:00:00:00:00:01")
    (tmp_path / source.name).mkdir()
    (tmp_path / source.name / vm_fork.ROOT).touch()
    template = vm_fork.Template(tmp_path, [source], [512], 2, {})
    monkeypatch.setattr(os, "urandom", lambda n: bytes([2]) * n)

    worker = template._worker(source, "vf1", "queue", None, 512)

    assert worker.ip == source.ip
    assert worker.mac != source.mac
    assert worker.name == "vf1"


@pytest.mark.parametrize("asked", [False, True])
def test_a_worker_merges_unless_the_queue_said_no_ksm(tmp_path, asked):
    # Every template source is made with --no-ksm.
    source = VMInfo("vf1-source", "10.77.0.15", no_ksm=True)
    (tmp_path / source.name).mkdir()
    (tmp_path / source.name / vm_fork.ROOT).touch()
    key = {"create": ["create", "x", *(["--no-ksm"] if asked else [])]}
    template = vm_fork.Template(tmp_path, [source], [512], 2, key)

    assert template._worker(source, "vf1", "q", None, 512).no_ksm is asked


def _launchable(tmp_path, monkeypatch, sources, cluster=None, key=None):
    """A template whose launch() stops short of QEMU."""
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path / "sockets")
    monkeypatch.setattr(vm_state, "OVERLAYS", tmp_path / "overlays")
    for name in ("sockets", "overlays"):
        (tmp_path / name).mkdir()
    for source in sources:
        (tmp_path / source.name).mkdir()
        (tmp_path / source.name / vm_fork.ROOT).touch()
    monkeypatch.setattr(vm_fork, "_ip_alloc_lock", contextlib.nullcontext)
    monkeypatch.setattr(
        vm_fork.fork_net,
        "network",
        lambda **kw: contextlib.nullcontext(tmp_path),
    )
    monkeypatch.setattr(vm_fork, "_parallel", lambda vms, work: None)
    monkeypatch.setattr(vm_launch, "launch_together", lambda vms, **kw: None)
    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "resume_all", lambda vms: 0)
    return vm_fork.Template(
        tmp_path, sources, [512] * len(sources), 2, key or {}, cluster
    )


def test_a_fork_is_claimed_for_its_queue(tmp_path, monkeypatch):
    source = VMInfo("vf1-source", "10.77.0.15")
    key = {
        "deploy": [["deploy-lustre", "vf1-source", "--lustre-tree", "/src/t"]],
        "staging": ["/src/t/.ltvm-staging/rocky9", "id"],
    }
    template = _launchable(tmp_path, monkeypatch, [source], key=key)
    template.launch("vf1", "suite-queue:/q", 1)

    claim = vm_claim.all_claims()["vf1"]
    assert (claim.owner, claim.tree) == ("suite-queue:/q", "/src/t")
    monkeypatch.setenv("LTVM_OWNER_ID", "claude:other")
    with pytest.raises(vm_claim.ClaimHeld, match="suite-queue:/q"):
        vm_claim.check("vf1", "deploy to")


def test_every_node_of_a_cluster_fork_is_claimed(tmp_path, monkeypatch):
    sources = [
        VMInfo("t1-srv", "10.77.0.100"),
        VMInfo("t1-c1", "10.77.0.101"),
    ]
    cluster = ClusterInfo(
        "t1", nodes=[{"name": s.name, "roles": ["client"]} for s in sources]
    )
    template = _launchable(tmp_path, monkeypatch, sources, cluster)
    template.launch("vf1", "suite-queue:/q", 1)

    owners = {n: c.owner for n, c in vm_claim.all_claims().items()}
    assert owners == {
        "vf1-srv": "suite-queue:/q",
        "vf1-c1": "suite-queue:/q",
    }


def test_a_cluster_fork_starts_its_nodes_together(tmp_path, monkeypatch):
    sources = [
        VMInfo("t1-srv", "10.77.0.100"),
        VMInfo("t1-c1", "10.77.0.101"),
    ]
    cluster = ClusterInfo(
        "t1", nodes=[{"name": s.name, "roles": ["client"]} for s in sources]
    )
    template = _launchable(tmp_path, monkeypatch, sources, cluster)
    started = []

    def launch_together(vms, *, wait_seconds, incoming, waits, ram):
        started.append([vm.name for vm in vms])
        assert (wait_seconds, incoming) == (7, True)
        waits["launch_lock"] = 3.0

    monkeypatch.setattr(vm_launch, "launch_together", launch_together)
    waits: dict[str, float] = {}
    stages: dict[str, float] = {}
    template.launch("vf1", "suite-queue:/q", 7, waits=waits, stages=stages)
    assert started == [["vf1-srv", "vf1-c1"]]
    assert waits == {"launch_lock": 3.0}
    assert set(stages) == {"overlays", "launch", "load", "identify"}


def test_a_forked_pair_shares_raw_copies_of_the_frozen_disks(
    tmp_path, monkeypatch
):
    sources = [
        VMInfo("t1-mds1", "10.77.0.100", mdt_disks=2, share_disks=True),
        VMInfo("t1-mds1f", "10.77.0.101", disks_from="t1-mds1"),
        VMInfo("t1-oss1", "10.77.0.102", ost_disks=1),
    ]
    nodes = [{"name": s.name, "roles": ["mds"]} for s in sources]
    nodes[1] = {
        "name": "t1-mds1f",
        "roles": ["failover"],
        "failover_for": "t1-mds1",
    }
    template = _launchable(
        tmp_path, monkeypatch, sources, ClusterInfo("t1", nodes=nodes)
    )
    for source in sources:
        for i, _ in enumerate(source.disk_paths(), 1):
            disk = tmp_path / source.name / vm_fork._disk(i)
            disk.write_bytes(f"{source.name} {i}".encode())
            disk.chmod(0o400)

    def parallel(vms, work):
        if work.__name__ == "overlays":
            for vm in vms:
                work(vm)

    overlays = []
    monkeypatch.setattr(vm_fork, "_parallel", parallel)
    monkeypatch.setattr(
        vm_fork,
        "_overlay",
        lambda path, backing, fmt: overlays.append(path.name),
    )
    monkeypatch.setattr(
        vm_fork, "_copy_disk", lambda src, dst, reflink: shutil.copy(src, dst)
    )
    vms = template.launch("vf1", "suite-queue:/q", 1)

    primary, partner, oss = vms
    assert partner.disks_from == "vf1-mds1"
    assert ClusterInfo.load("vf1").get_nodes()[1].failover_for == "vf1-mds1"
    assert [d.read_bytes() for d in primary.disk_paths()] == [
        b"t1-mds1 1",
        b"t1-mds1 2",
    ]
    assert os.access(primary.disk_paths()[0], os.W_OK)
    assert [n for n in overlays if "disk" in n] == [oss.disk_paths()[0].name]
    oss.disk_paths()[0].touch()
    args = [" ".join(qemu_run.data_disk_args(vm)) for vm in vms]
    assert args[0] == args[1]
    assert args[0].count("share-rw=on") == args[0].count("format=raw") == 2
    assert args[0].count("cache=none") == 2
    assert "format=qcow2" in args[2]


def test_a_failover_template_hides_its_management_addresses(tmp_path):
    real = tmp_path / "real"
    real.write_text('#!/bin/sh\necho "${1:-name}" 10.78.0.101 10.77.0.101\n')
    real.chmod(0o755)
    script = vm_fork._HOSTNAME.replace("/usr/bin/hostname", str(real))

    def hostname(*args):
        return subprocess.run(
            ["bash", "-c", script, "hostname", *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()

    assert hostname("-I") == ["-I", "10.77.0.101"]
    assert hostname("-s") == ["-s", "10.78.0.101", "10.77.0.101"]
    assert hostname() == ["name", "10.78.0.101", "10.77.0.101"]


@pytest.mark.parametrize("failover", ["", "mds+oss"])
def test_only_a_failover_template_replaces_hostname(
    tmp_path, monkeypatch, failover
):
    cfg = {
        "prefix": "vf1",
        "shapes": {"c": suite_shape.parse(f"cluster:failover={failover}", {})},
    }
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [], "vms": []},
        queue_ops.Ops(cfg, tmp_path),
    )
    q.forks.cache = fork_cache.Cache(tmp_path / "cache")
    q.forks.cache.root.mkdir(parents=True)
    hidden = []
    monkeypatch.setattr(
        vm_fork.fork_net,
        "network",
        lambda **kw: contextlib.nullcontext(tmp_path),
    )
    monkeypatch.setattr(q.forks, "disk_bytes", lambda shape: 0)
    monkeypatch.setattr(q.ops, "create", lambda *a: True)
    monkeypatch.setattr(q.ops, "owned", lambda *a: True)
    monkeypatch.setattr(q.ops, "destroy", lambda *a: True)
    monkeypatch.setattr(q.ops, "save_console", lambda *a: None)
    monkeypatch.setattr(q.ops, "deploy", lambda *a: False)
    monkeypatch.setattr(VMInfo, "load", lambda name: VMInfo(name, ""))
    monkeypatch.setattr(
        vm_fork, "hide_management_address", lambda vm: hidden.append(vm.name)
    )
    with pytest.raises(RuntimeError, match="deploy did not complete"):
        q.forks.build_template(
            "vf1-t1", Job(id="1", suite="mmp", shape="c"), {}
        )
    assert hidden == (q.ops.nodes("vf1-t1", "c") if failover else [])


def test_a_new_qemu_decides_the_templates_network(tmp_path, monkeypatch):
    """A QEMU with the vnet-hdr option gets clusters that use it, from
    templates of their own; other templates keep their keys."""
    cfg = {
        "prefix": "vf1",
        "image_lustre": {"version": "x"},
        "shapes": suite_shape.shapes_from_args([], {}),
    }
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [], "vms": []},
        queue_ops.Ops(cfg, tmp_path),
    )
    q.forks.cache = fork_cache.Cache(tmp_path / "cache")
    q.forks.cache.root.mkdir(parents=True)
    qemu = tmp_path / "qemu"
    monkeypatch.setattr(
        suite_fork,
        "resolve_os_artifacts",
        lambda *a, **kw: MagicMock(image=qemu, kernel=qemu, arch="x86_64"),
    )
    monkeypatch.setattr(
        suite_fork, "qemu_binary_for_arch", lambda arch: str(qemu)
    )
    monkeypatch.setattr(vm_fork, "host_inputs", lambda: {})
    monkeypatch.setattr(q.forks, "disk_bytes", lambda shape: 0)
    monkeypatch.setattr(q.ops, "owned", lambda *a: False)
    made = []

    def network(**kw):
        made.append(kw)
        raise RuntimeError("no network")

    monkeypatch.setattr(fork_net, "network", network)
    keys = {}
    for has, text in ((False, b"vnet-hdr=on|off\0"), (True, b"\0vnet-hdr\0")):
        # The same path both times: an upgrade under a running queue.
        qemu.write_bytes(text)
        for shape in ("single", "cluster"):
            job = Job(id="1", suite="sanity", shape=shape)
            keys[shape, has] = q.forks.template_inputs(job)
        with pytest.raises(RuntimeError, match="no network"):
            q.forks.build_template("vf1-t1", job, keys["cluster", has])
    assert [kw["vnet_hdr"] for kw in made] == [False, True]
    assert keys["cluster", True].pop("vnet_hdr") is True
    for (shape, _), key in keys.items():
        assert "vnet_hdr" not in key, shape


def test_a_cluster_fork_does_not_wait_for_another_cluster(
    tmp_path, monkeypatch
):
    from tests.test_suite_queue import FakeOps, _job, _queue

    job = _job("sanity", ["1"], 50)
    job.shape = "cluster"
    job.fork_group = "shared"
    job.fork_base = True
    q = _queue(tmp_path, [job], FakeOps({}), fork=True, resource_target=85)
    template = vm_fork.Template(
        tmp_path, [], [512, 512], 1, {}, ClusterInfo("t1", nodes=[])
    )
    digest = vm_fork.template_id({})
    q.forks.ready["shared"] = digest
    q.forks.templates[digest] = template
    q.forks.leases[digest] = contextlib.nullcontext()
    held, waiting = [], []

    def inputs(job):
        waiting.append(q.live_record("tt-cl1")["waiting"]["reason"])
        return {}

    monkeypatch.setattr(q.forks, "template_inputs", inputs)
    monkeypatch.setattr(suite_fork, "layout", lambda spec: None)

    def launch(self, name, owner, wait, *, layout, waits, stages):
        held.append(q.machines.cluster_create.locked())
        waits["launch_lock"] = 40.0
        stages["load"] = 0.5
        return [VMInfo(f"{name}-{n}", "", last_boot=5) for n in ("a", "b")]

    monkeypatch.setattr(vm_fork.Template, "launch", launch)
    clock = iter([100.0, 145.0, 146.0])
    monkeypatch.setattr(queue_machines, "time", MagicMock(wraps=time))
    monkeypatch.setattr(queue_machines.time, "monotonic", lambda: next(clock))
    # The waits are measured by the other one.
    monkeypatch.setattr(queue_base, "now", lambda: 1000.0)
    with q.machines.cluster_create:
        worker = threading.Thread(
            target=q.machines.bring_up_fork,
            args=("tt-cl1", 1, job),
            daemon=True,
        )
        worker.start()
        worker.join(60)
        assert held == [True]
    rec = q.live_record("tt-cl1")
    assert rec is not None and rec["up"]
    assert waiting == ["inputs"]
    assert rec["waits"] == {"inputs": 0.0, "launch_lock": 40.0}
    assert rec["fork_startup_s"] == 6.0
    assert rec["fork_stages"] == {"load": 0.5}


def test_a_fork_does_not_take_a_name_another_session_claimed(
    tmp_path, monkeypatch
):
    source = VMInfo("vf1-source", "10.77.0.15")
    template = _launchable(tmp_path, monkeypatch, [source])
    vm_claim.claim("vf1", owner="claude:other")
    with pytest.raises(vm_claim.ClaimHeld, match="claude:other"):
        template.launch("vf1", "suite-queue:/q", 1)
    assert not list((tmp_path / "sockets").iterdir())


def test_worker_ssh_is_pinned_and_admission_counts_pss(tmp_path, monkeypatch):
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    vm = VMInfo(
        "vf1",
        "10.77.0.16",
        fork_ram="/test/guest.ram",
        fork_mb=550,
        ssh_port=32001,
    )
    vm.save()
    host, opts = ssh_endpoint(vm.ssh_host)
    assert host == "127.0.0.1"
    assert opts[opts.index("StrictHostKeyChecking=yes") - 1] == "-o"
    assert f"UserKnownHostsFile={vm.fork_key_path}" in opts
    assert "Port=32001" in opts
    monkeypatch.setattr(mem_packing, "pss_mb", lambda pid: 780)
    assert admission.working_mb(vm) == 780
    template = vm_fork.Template(tmp_path, [vm], [1200], 1, {})
    monkeypatch.setattr(mem_packing, "pss_mb", lambda pid: 300)
    template.measure_workers([vm])
    assert template.working_mb == 600
    assert VMInfo.load(vm.name).fork_mb == 600


@pytest.mark.usefixtures("x86_host")
def test_suites_on_one_shape_are_one_group(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_fork, "BASE_MAX_JOBS", 0)
    shapes = {
        "single": _single(),
        "slow": _single(slow=1),
        "disk5g": _single(disk="5G"),
    }
    jobs = [
        Job(id="1", suite=suite, shape=shape, env=env, tests=["1"])
        for suite, shape, env in (
            ("sanity", "single", []),
            ("sanityn", "single", []),
            ("sanity", "slow", []),
            ("sanity", "disk5g", []),
            ("sanity", "single", ["SHARED_KEY=true"]),
        )
    ]
    for job in jobs:
        job.state = "pending"
    cfg = {"fork": True, "lustre_tree": str(tmp_path), "shapes": shapes}
    assert queue_plan.plan_forks(jobs, cfg, check=lambda: None) is None
    first, *others = [job.fork_group for job in jobs]
    assert others[:2] == [first, first]
    assert len({first, *others}) == 3


def _single(**settings):
    spec = {"kind": "single", "vcpus": 4, "mem": 1792, "mdts": 2, "osts": 4}
    return spec | {"mgs": 0, "fs2": 0, "slow": 0, "disk": ""} | settings


def _planned(shapes, names, **cfg):
    jobs = [
        Job(id=str(i), suite="sanity", shape=n, tests=["1"])
        for i, n in enumerate(names)
    ]
    for job in jobs:
        job.state = "pending"
    cfg = {"fork": True, "lustre_tree": "/t", "shapes": shapes} | cfg
    assert queue_plan.plan_forks(jobs, cfg, check=lambda: None) is None
    return jobs, cfg


@pytest.mark.usefixtures("x86_host")
def test_shapes_with_few_jobs_share_the_base_template():
    shapes = {
        "single": _single(),
        "mgt": _single(mgs=1),
        "osts8": _single(osts=8),
        "disk5g": _single(disk="5G"),
        "mem2560": _single(mem=2560),
        "osts20": _single(osts=20),
        "c2": {"kind": "cluster"},
    }
    names = ["single"] * 4 + ["mgt"] * 3 + list(shapes)[2:]
    jobs, _ = _planned(shapes, names)
    based = {j.shape for j in jobs if j.fork_base}
    # mem2560 is another node, for which one base would serve one shape.
    assert based == {"mgt", "osts8", "disk5g"}
    assert len({j.fork_group for j in jobs if j.fork_base}) == 1
    assert len({j.fork_group for j in jobs}) == 5


@pytest.mark.usefixtures("x86_host")
def test_whpx_shapes_get_no_base_template(monkeypatch):
    shapes = {"a": _single(mgs=1), "b": _single(osts=8)}
    jobs, cfg = _planned(shapes, list(shapes))
    assert all(job.fork_base for job in jobs)

    monkeypatch.setenv("LTVM_BACKEND", "whpx")
    assert queue_plan.plan_forks(jobs, cfg, check=lambda: None)
    for job in jobs:
        assert not {"fork_base", "fork_group"} & set(vars(job))
        assert job.fork_reason == "the WHPX backend"


@pytest.mark.usefixtures("x86_host")
def test_one_small_shape_keeps_its_mounted_template():
    shapes = {"single": _single(), "mgt": _single(mgs=1)}
    jobs, _ = _planned(shapes, ["single"] * 4 + ["mgt"])
    assert not any(j.fork_base for j in jobs)


@pytest.mark.usefixtures("x86_host")
def test_what_makes_another_machine_stays_off_the_base(monkeypatch):
    shapes = {"mgt": _single(mgs=1), "osts8": _single(osts=8)}
    warp = {"timewarp_shapes": ["mgt"]}
    jobs, _ = _planned(shapes, list(shapes), **warp)
    assert all(j.fork_base for j in jobs)
    for cfg in ({**warp, "timewarp_vcpus": 2}, {"disk_size": "1G"}):
        jobs, _ = _planned(shapes, list(shapes), **cfg)
        assert not any(j.fork_base for j in jobs)
    # Then only create --timewarp makes a VM that has it.
    monkeypatch.setattr(suite_fork.timewarp, "by_default", lambda: False)
    jobs, _ = _planned(shapes, list(shapes), **warp)
    assert not any(j.fork_base for j in jobs)


@pytest.mark.usefixtures("x86_host")
def test_base_template_is_one_machine_for_its_shapes(tmp_path):
    shapes = {
        "fs2": _single(mgs=1, fs2=1),
        "osts8": _single(osts=8),
        "disk5g": _single(disk="5G", slow=1),
    }
    jobs, cfg = _planned(shapes, list(shapes))
    ops = queue_ops.Ops(cfg, tmp_path)
    argvs = {
        tuple(ops.create_argv("t", queue_forks.template_shape(j))) for j in jobs
    }
    assert len(argvs) == 1
    argv = argvs.pop()
    # 4 MDTs, the MGT and fs2mds; 8 OSTs, fs2ost and fs3ost.
    assert argv[argv.index("--mdt-disks") + 1] == "6"
    assert argv[argv.index("--ost-disks") + 1] == "10"
    assert "--disk-size" not in argv


def test_a_base_fork_has_the_layout_of_its_shape(tmp_path, monkeypatch):
    source = VMInfo("src", "10.77.0.15", mdt_disks=6, ost_disks=10)
    template = _launchable(tmp_path, monkeypatch, [source])
    grown = []
    monkeypatch.setattr(
        vm_fork, "_grow_disks", lambda vm: grown.append(vm.name)
    )
    want = suite_fork.layout(_single(mgs=1))
    template.launch("vf1", "suite-queue:/q", 1, layout=want)
    vm = VMInfo.load("vf1")
    assert (vm.mdt_disks, vm.ost_disks, vm.spare_disks) == (3, 4, 9)
    assert len(vm.disk_paths()) == 16
    assert not grown

    want = suite_fork.layout(_single(disk="5G"))
    template.launch("vf2", "suite-queue:/q", 1, layout=want)
    assert VMInfo.load("vf2").disk_size == 5 << 30
    assert grown == ["vf2"]


@pytest.mark.skipif(sys.platform != "linux", reason="has no memfd")
def test_another_process_can_open_the_ram_of_one_that_was_root():
    code = """
import ctypes, subprocess
from ltvm_pkg import vm_fork
from ltvm_pkg.vm_state import VMInfo
ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # as setuid() leaves it
with vm_fork.memory_file(VMInfo("v", "", mem=1)) as path:
    subprocess.run(["cmp", "-n", "9", path, "/dev/zero"], check=True)
"""
    subprocess.run(
        [sys.executable, "-c", code], check=True, cwd=Path(__file__).parents[1]
    )


@pytest.mark.skipif(sys.platform != "linux", reason="macOS punches no holes")
def test_the_zeros_of_a_template_take_no_room(tmp_path):
    ram = tmp_path / "guest.ram"
    ram.write_bytes(bytes(1 << 20) + b"x")
    ram.chmod(0o400)  # as freeze() leaves it
    before = ram.stat()
    vm_fork.free_zeros(ram)
    after = ram.stat()
    assert after.st_blocks < before.st_blocks and after.st_size == (1 << 20) + 1
    assert after.st_mode == before.st_mode


@pytest.mark.usefixtures("portable_copy")
def test_cluster_boot_shares_ram_and_copies_each_root(tmp_path, monkeypatch):
    from ltvm_pkg import vm_net

    monkeypatch.setattr(vm_state, "OVERLAYS", tmp_path)
    monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
    nodes = [
        VMInfo(f"co1-c{i}", f"192.0.2.{i}", cluster_fork=True)
        for i in (1, 2, 3)
    ]
    restored = {}
    identities = []

    def launch(vms, *, ram, incoming, **kwargs):
        assert incoming
        restored.update({vm.name: ram[vm.name] for vm in vms})

    def save(vm, path, **kwargs):
        path.write_text(vm.name)

    def load(vm, path, **kwargs):
        assert path.read_text() == restored[vm.name].read_text()
        assert vm.overlay_path.read_text() == path.read_text()
        vm.overlay_path.write_text("private")

    monkeypatch.setattr(vm_launch, "launch_together", launch)
    monkeypatch.setattr(qemu_run, "kill_qemu", lambda vm: None)
    monkeypatch.setattr(vm_net, "provision_vm_ssh", lambda *a: None)
    monkeypatch.setattr(vm_fork, "_quiesce", lambda vm: "")
    monkeypatch.setattr(vm_fork, "_ignore_shared", lambda *a: None)
    monkeypatch.setattr(
        vm_fork, "_identify", lambda vm: identities.append(vm.name)
    )
    qmp = vm_fork.mem_snapshot_qmp
    monkeypatch.setattr(qmp, "pause_all", lambda vms: None)
    monkeypatch.setattr(qmp, "resume_all", lambda vms: None)
    monkeypatch.setattr(qmp, "save_ram", save)
    monkeypatch.setattr(qmp, "load_ram", load)
    groups = {tmp_path / "0": nodes[:2], tmp_path / "1": nodes[2:]}
    for vm in nodes:
        vm.save()
    for kept, (first, *_) in groups.items():
        kept.mkdir()
        ram = tmp_path / "ram"
        ram.write_text(first.name)
        first.overlay_path.write_text(first.name)
        vm_fork.freeze_node(first, kept, ram)
        # It can still boot, should this create be killed now.
        assert first.overlay_path.read_text() == first.name
    vm_fork.fork_nodes(groups, 0)
    for vm in nodes:
        saved = VMInfo.load(vm.name)
        assert saved.cluster_fork and not saved.fork_ram
        assert saved.ssh_host == vm.ip
        assert vm.overlay_path.read_text() == "private"
    assert restored["co1-c1"] == restored["co1-c2"] != restored["co1-c3"]
    assert sorted(identities) == [vm.name for vm in nodes]


def test_kerberos_setup_is_part_of_the_template_key(tmp_path, monkeypatch):
    cfg = {
        "image_lustre": {"version": "x"},
        "shapes": suite_shape.shapes_from_args(["k=cluster:krb5=1"], {}),
    }
    ops = queue_ops.Ops(cfg, tmp_path)
    queue = suite_queue.Queue(
        tmp_path, {"config": cfg, "jobs": [], "vms": []}, ops
    )
    image = tmp_path / "image"
    image.touch()
    monkeypatch.setattr(
        suite_fork,
        "resolve_os_artifacts",
        lambda *a, **kw: MagicMock(image=image, kernel=image, arch="x86_64"),
    )
    monkeypatch.setattr(
        suite_fork, "qemu_binary_for_arch", lambda arch: str(image)
    )
    monkeypatch.setattr(vm_fork, "host_inputs", lambda: {})
    plain, kerberos = (
        queue.forks.template_inputs(Job(id="1", suite="sanity", shape=shape))
        for shape in ("cluster", "k")
    )
    assert vm_fork.template_id(plain) != vm_fork.template_id(kerberos)
    deployed = []
    monkeypatch.setattr(
        ops, "_ltvm", lambda name, argv, *a: deployed.append(argv) or True
    )
    assert ops.deploy("template", "k")
    assert kerberos["deploy"] == deployed
    assert deployed[-1] == ["cluster", "krb5", "template"]
