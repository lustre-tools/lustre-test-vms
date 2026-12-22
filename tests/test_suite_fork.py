import contextlib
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
from pathlib import Path

import pytest

from ltvm_pkg import (
    fork_cache,
    fork_net,
    mem_packing,
    qemu_run,
    suite_fork,
    suite_queue,
    suite_run,
    suite_shape,
    vm_claim,
    vm_commands,
    vm_fork,
    vm_state,
)
from ltvm_pkg.vm_net import ssh_endpoint
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.host_marks import x86_host  # noqa: F401

_probe_host = suite_fork.host_problem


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
    ("machine", "patched", "migration", "problem"),
    [
        ("q35,accel=kvm", True, True, None),
        ("q35,accel=kvm", False, True, "private page reporting patch"),
        ("q35,accel=kvm", True, False, "migrate device state"),
        ("q35,accel=hvf", True, True, "accelerator"),
        ("q35,accel=whpx", True, True, "accelerator"),
    ],
)
def test_host_probes_features(
    tmp_path, monkeypatch, machine, patched, migration, problem
):
    qemu = tmp_path / "qemu"
    qemu.write_bytes(
        b"QEMU_TEMPLATE_ANON_RECLAIM\0" if patched else b"ltvm-11.2.0-1"
    )
    monkeypatch.setattr(suite_fork, "qemu_binary_for_arch", lambda: str(qemu))
    monkeypatch.setattr(suite_fork, "qemu_machine_for_arch", lambda: machine)
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv)
        replies = [{"id": "kvm", "return": {"enabled": True}}]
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
    assert len(calls) == int(patched and machine.endswith("kvm"))


@pytest.mark.parametrize(
    ("system", "machine", "target"),
    [
        ("Darwin", "arm64", None),
        ("Darwin", "arm64", "rocky9"),
        ("Darwin", "x86_64", "rocky9"),
        ("Linux", "aarch64", None),
        ("Linux", "aarch64", "rocky9"),
    ],
)
def test_macos_and_arm64_queues_use_ordinary_vms(
    tmp_path, monkeypatch, system, machine, target
):
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text("test_1() { true; }\n")
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.delenv("LTVM_FORCE_TCG", raising=False)
    monkeypatch.setattr(
        suite_fork.subprocess, "run", lambda *a, **kw: pytest.fail("ran QEMU")
    )
    cfg = {"fork": True, "lustre_tree": str(tmp_path), "target": target}
    jobs = [{"id": "1", "suite": "sanity", "tests": ["1"], "state": "pending"}]
    note = suite_queue.plan_forks(jobs, cfg, check=_probe_host)
    assert note is not None
    assert note.startswith("Using ordinary VMs for this queue")
    assert "accelerator" in note
    assert "fork_group" not in jobs[0]

    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": jobs, "vms": []},
        suite_queue.Ops(cfg, tmp_path),
    )
    q.fork_cache = fork_cache.Cache(tmp_path / "cache")
    assert q.fork_plan() == []
    assert q.pending_for("vf1", ordinary=True)
    assert not q.fork_cache.root.exists()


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
            "sanity:FAILURE_MODE=HARD",
            "--lustre-tree",
            str(tmp_path),
            "--dry-run",
            "--json",
            *flags,
        ]
    )
    assert suite_queue.cmd_suite_queue(args) == 0
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert plan["config"]["fork"] is enabled
    assert len(plan["jobs"]) == 2
    assert sum("fork_group" in job for job in plan["jobs"]) == eligible
    assert captured.err.count("Using ordinary VMs") == notes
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
    (tmp_path / suite_queue.STATE).write_text(
        json.dumps({"config": saved, "jobs": [job]})
    )
    calls = []

    def probe():
        calls.append(True)
        return "KVM is unavailable"

    def run(queue, held):
        assert bool(queue.cfg.get("fork")) is enabled
        assert "fork_group" not in queue.jobs()[0]
        return 0

    monkeypatch.setattr(suite_fork, "host_problem", probe)
    monkeypatch.setattr(suite_queue, "prepare_resume", lambda queue: None)
    monkeypatch.setattr(suite_queue, "_run", run)
    args = ltvm.build_parser().parse_args(
        ["suite", "queue", "--resume", str(tmp_path), *flags]
    )
    assert suite_queue.cmd_suite_queue(args) == 0
    assert len(calls) == checks


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    "helper",
    [
        "reset_guest() {\n\treboot\n}\n",
        "reset_guest() { echo $#; reboot; }\n",
        "reset_guest() { reboot_node mds1; }\n",
        "reset_guest() { shutdown_node mds1; }\n",
    ],
)
def test_reboot_in_a_selected_test_uses_the_ordinary_path(tmp_path, helper):
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text(
        helper + "test_1() {\n\ttrue\n}\ntest_2() {\n\treset_guest\n}\n"
    )
    spec = {"kind": "single"}
    job = {"suite": "sanity", "tests": ["1"]}
    assert suite_fork.job_problem({}, spec, job, str(tmp_path)) is None
    job["tests"].append("2")
    assert "reboot" in suite_fork.job_problem({}, spec, job, str(tmp_path))


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize(
    "assignment", ["FAILURE_MODE=HARD", "local FAILURE_MODE='HARD'"]
)
def test_framework_hard_failover_uses_ordinary_workers(tmp_path, assignment):
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "recovery-small.sh").write_text(
        "test_135() { fail mds1; }\n"
        f"kill_mds() {{ {assignment}; fail mds1; }}\n"
        "test_136() { kill_mds; }\n"
    )
    spec = {"kind": "cluster"}
    job = {"suite": "recovery-small", "tests": ["135"]}
    assert suite_fork.job_problem({}, spec, job, str(tmp_path)) is None
    job["tests"].append("136")
    assert "hard failure mode" in suite_fork.job_problem(
        {}, spec, job, str(tmp_path)
    )


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("env", ["mds_HOST=external", "OST1_HOST=external"])
def test_shared_network_environment_is_ineligible(env):
    job = {"suite": "sanity", "tests": ["1"], "env": [env]}
    assert (
        suite_fork.job_problem({}, {"kind": "single"}, job, "")
        == "shared network settings"
    )


@pytest.mark.parametrize(
    ("spec", "opts"), [({"ost_pi": "type1"}, []), ({}, ["--nvme=1G"])]
)
def test_nvme_shapes_are_ineligible(spec, opts):
    job = {"suite": "sanity", "tests": ["1"]}
    assert suite_fork.job_problem(
        {"create_opts": opts}, {"kind": "single", **spec}, job, ""
    )


@pytest.fixture
def whpx_plan(tmp_path, monkeypatch):
    """Plans one job of a kind for a site default backend, on a host whose
    own QEMU can fork."""
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text("test_1() { true; }\n")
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
        job = {
            "id": "1",
            "suite": "sanity",
            "tests": ["1"],
            "state": "pending",
            "est": 1,
            "shape": kind,
        }
        note = suite_queue.plan_forks([job], cfg, check=lambda: None)
        return cfg, job, note

    return plan


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("kind", ["single", "cluster"])
@pytest.mark.parametrize("timewarp", [False, True])
def test_whpx_machines_are_never_planned_as_forks(whpx_plan, kind, timewarp):
    _cfg, job, note = whpx_plan(kind, "", timewarp=timewarp)
    assert "fork_group" in job and note is None

    _cfg, job, note = whpx_plan(kind, "whpx", timewarp=timewarp)
    assert "fork_group" not in job
    assert job["fork_reason"] == "the WHPX backend"
    assert "the WHPX backend" in note

    key = "cluster_create_opts" if kind == "cluster" else "create_opts"
    for opts in (["--backend", "whpx"], ["--backend=whpx"]):
        _cfg, job, _note = whpx_plan(kind, "", timewarp=timewarp, **{key: opts})
        assert job["fork_reason"] == "the WHPX backend"


@pytest.mark.usefixtures("x86_host")
@pytest.mark.parametrize("kind", ["single", "cluster"])
@pytest.mark.parametrize("timewarp", [False, True])
def test_a_queue_planned_before_whpx_became_the_default_does_not_fork(
    tmp_path, monkeypatch, whpx_plan, kind, timewarp
):
    from tests.test_suite_queue import FakeOps, _queue

    cfg, job, _note = whpx_plan(kind, "", timewarp=timewarp)
    group = job["fork_group"]
    monkeypatch.setenv("LTVM_BACKEND", "whpx")

    q = _queue(tmp_path, [job], FakeOps({}), **cfg)
    q.fork_cache = fork_cache.Cache(tmp_path / "cache")
    with pytest.raises(RuntimeError, match="the WHPX backend"):
        q._template_inputs(job)

    # A template made while the default was native is still ready.
    key = {"shape": kind}
    digest = vm_fork.template_id(key)
    template = vm_fork.Template(tmp_path / "t", [], [512], 1, key)
    monkeypatch.setattr(
        template, "launch", lambda *a, **kw: pytest.fail("launched a fork")
    )
    q.fork_ready[group] = digest
    q.templates[digest] = template
    q.fork_leases[digest] = open(os.devnull)
    monkeypatch.setattr(q, "gate", lambda *args: None)
    monkeypatch.setattr(q, "tear_down", lambda *args: True)
    assert q.bring_up_fork("tt-1", 1, job) is False

    assert q.fork_plan() == []
    assert "fork_group" not in job and job["fork_fallback"]


def test_a_whpx_vm_is_never_launched_as_a_fork(tmp_path, monkeypatch):
    vm = VMInfo("vf1", "10.77.0.15", backend="whpx")
    template = vm_fork.Template(tmp_path, [vm], [512], 1, {})
    for step in ("_quiesce", "_identify"):  # the guest's clock is set here
        monkeypatch.setattr(
            vm_fork, step, lambda vm: pytest.fail("ran the fork guest code")
        )
    with pytest.raises(ValueError, match="WHPX VM cannot be forked"):
        template.launch("vf1", "suite-queue:/q", 1)
    with pytest.raises(ValueError, match="WHPX VM cannot be forked"):
        vm_fork.freeze([vm], tmp_path, tmp_path, {}, "", 0, None, {})


@pytest.mark.usefixtures("x86_host")
def test_timewarp_jobs_can_fork_but_snapshots_cannot(tmp_path):
    scripts = tmp_path / "lustre" / "tests"
    scripts.mkdir(parents=True)
    (scripts / "sanity.sh").write_text("test_1() {\n\ttrue\n}\n")
    spec, job = {"kind": "single"}, {"suite": "sanity", "tests": ["1"]}
    cfg = {"timewarp": True}
    assert suite_fork.job_problem(cfg, spec, job, str(tmp_path)) is None
    cfg["snapshots"] = True
    assert (
        suite_fork.job_problem(cfg, spec, job, str(tmp_path))
        == "per-VM snapshots"
    )


def test_staging_identity_matches_a_symlinked_tree(tmp_path, monkeypatch):
    tree = tmp_path / "real"
    tree.mkdir()
    symlink = tmp_path / "link"
    symlink.symlink_to(tree)
    image = tree / "image"
    kernel = tree / "kernel"
    image.touch()
    kernel.touch()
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
        "ltvm_pkg.cli.deploy.staging_is_fresh", lambda *a, **kw: True
    )
    monkeypatch.setattr(
        suite_fork.staging_sources, "needs_refresh", lambda *a: False
    )
    spec, job = {"kind": "single"}, {"suite": "sanity"}
    real = suite_fork.inputs({"lustre_tree": str(tree)}, spec, job, [], [])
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
        {"id": str(i), "state": "pending", "fork_group": "sanity"}
        for i in range(jobs)
    ]
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": pending},
        suite_queue.Ops(cfg, tmp_path),
    )
    borrowed = []

    def borrow(group, key):
        borrowed.append(group)
        return warm

    monkeypatch.setattr(q, "_template_inputs", lambda job, checked=None: {})
    monkeypatch.setattr(q, "borrow_template", borrow)
    monkeypatch.setattr(q.fork_cache, "expire", lambda: None)
    assert len(q.fork_plan()) == builds
    assert borrowed == ["sanity"]


def test_queue_builds_distinct_templates_in_parallel(tmp_path, monkeypatch):
    cfg = {"fork": True, "prefix": "vf1", "max_vms": 2}
    jobs = [
        {"state": "pending", "id": group, "fork_group": group, "est": 1}
        for group in ("sanity", "replay")
    ]
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": jobs, "vms": []},
        suite_queue.Ops(cfg, tmp_path),
    )
    barrier = threading.Barrier(2)
    launches = []

    def prepare(group, task):
        assert not q.pending_for("vf1", ordinary=True)
        barrier.wait(3)
        with q.fork_changed:
            q.fork_ready[group] = group
            q.fork_building.remove(group)
            q.fork_changed.notify_all()

    def launch(vm, job):
        launches.append(job["id"])
        job["state"] = "done"
        return suite_queue.Outcome("pass", False)

    def fork(vm, idx, job):
        assert job["fork_group"] in q.fork_ready
        return True

    monkeypatch.setattr(
        q, "fork_plan", lambda **kw: [(j["fork_group"], j, {}) for j in jobs]
    )
    monkeypatch.setattr(q, "prepare_fork", prepare)
    monkeypatch.setattr(q, "bring_up_fork", fork)
    monkeypatch.setattr(
        q, "bring_up", lambda *args: pytest.fail("ordinary start")
    )
    monkeypatch.setattr(q, "launch", launch)
    monkeypatch.setattr(q, "tear_down", lambda *args: True)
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
    suite_queue.plan_forks([job], q.cfg, check=lambda: None)
    q.fork_cache = fork_cache.Cache(tmp_path / "cache")
    q.disk = suite_queue.DiskWatch(q, 0)
    forecast_kinds = []
    monkeypatch.setattr(
        q.disk.history,
        "forecast",
        lambda *a, kind: forecast_kinds.append(kind) or {},
    )
    monkeypatch.setattr(
        suite_queue.suite_schedule,
        "host",
        lambda target, owner, disk, caps: suite_queue.suite_schedule.Host(
            2000, 10, 24, disk, caps
        ),
    )
    key = {"shape": "single"}
    digest = vm_fork.template_id(key)
    monkeypatch.setattr(q, "_template_inputs", lambda j, checked=None: key)

    def build(name, entry, _key):
        assert q.allocations[name][0] is entry
        assert q.scheduled_job(entry, active=name).demand.mem > 512
        assert q.resource_key(entry, name)[2] == "template"
        assert entry["state"] == "pending"
        assert not q.select_job()
        if mode == "build-fails":
            return False
        path = q.fork_cache.root / digest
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
        assert job["state"] == "assigned"
        assert q.allocations[name][0] is job
        assert q.scheduled_job(job, active=name).demand.mem == 512
        assert q.resource_key(job, name)[2] == "fork"
        if mode == "clone-fails":
            raise RuntimeError("restore failed")
        ops.vms.add(name)
        return [VMInfo(name, "10.77.0.15", fork_mb=512)]

    monkeypatch.setattr(q, "_prepare_fork", build)
    monkeypatch.setattr(
        q, "check_fork_mount", lambda *args: "export MOUNT=yes\n"
    )
    monkeypatch.setattr(vm_fork.Template, "launch", fork)
    q.run()
    q.close_forks()
    assert job["state"] == "done"
    fallback = mode.endswith("fails")
    assert bool(job.get("fork_fallback")) == fallback
    assert ("fork_group" in job) == (mode == "fork")
    assert job["attempts"][0]["start"]["from"] == (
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
    assert not q.allocations


def test_cluster_template_releases_create_lock_after_nodes_start(
    tmp_path, monkeypatch
):
    cfg = {"prefix": "vf1", "max_vms": 1}
    job = {"state": "pending", "fork_group": "sanity", "shape": "cluster"}
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [job], "vms": []},
        suite_queue.Ops(cfg, tmp_path),
    )
    nodes = q.ops.nodes("vf1-t1", "cluster")
    checks = iter([True, False])

    class Builder:
        def wait(self, timeout):
            assert q.cluster_create.locked() == next(checks)
            if q.cluster_create.locked():
                raise subprocess.TimeoutExpired("builder", timeout)
            return 0

    monkeypatch.setattr(
        suite_queue.subprocess, "Popen", lambda *a, **kw: Builder()
    )
    monkeypatch.setattr(
        q.ops, "_infos", lambda *a: [VMInfo(n, "") for n in nodes]
    )
    monkeypatch.setattr(qemu_run, "is_running", lambda vm: True)
    assert q._prepare_fork("vf1-t1", job, {})


def test_cancelled_template_does_not_wait_for_the_helper(tmp_path, monkeypatch):
    cfg = {"prefix": "vf1", "max_vms": 1}
    job = {"state": "pending", "fork_group": "sanity"}
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [job], "vms": []},
        suite_queue.Ops(cfg, tmp_path),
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

    monkeypatch.setattr(suite_queue.subprocess, "Popen", popen)
    worker = threading.Thread(
        target=q._prepare_fork, args=("vf1-t1", job, {}), daemon=True
    )
    worker.start()
    try:
        assert wait_started.wait(3)
        with q.lock:
            job["state"] = "done"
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
    job = {"state": "done", "fork_group": "sanity"}
    q = suite_queue.Queue(
        tmp_path,
        {"config": cfg, "jobs": [job], "vms": []},
        suite_queue.Ops(cfg, tmp_path),
    )
    task = (1, job, {})
    q.fork_pending["sanity"] = task
    monkeypatch.setattr(
        q, "gate", lambda *args: pytest.fail("admitted a source")
    )
    assert q.claim_template("single") is None
    q.prepare_fork("sanity", task)
    assert not q.fork_pending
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
        tmp_path, {"config": {}, "jobs": []}, suite_queue.Ops({}, tmp_path)
    )
    queue.fork_cache = cache
    assert queue.borrow_template("sanity", key)
    saved = queue.templates[digest]
    saved.references = 1
    queue.release_fork(digest)
    assert saved.references == 0
    queue.close_forks()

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
    q.fork_cache = fork_cache.Cache(tmp_path / "cache")
    key = {"shape": "single"}
    digest = vm_fork.template_id(key)
    q.fork_ready["shared"] = digest
    q.templates[digest] = vm_fork.Template(
        q.fork_cache.root / digest, [], [512], 1, key
    )
    for idx, job in enumerate((first, second), 1):
        job["fork_group"] = "shared"
        q.reserve_job(f"tt-{idx}", job)

    assert q.bring_up_fork("tt-1", 1, first) is None
    assert q.bring_up_fork("tt-2", 2, second) is None
    assert "shared" in q.fork_pending
    assert not q.fork_ready
    assert q.templates[digest].references == 0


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
    monkeypatch.setattr(suite_queue.Ops, "_infos", lambda *args: [])
    monkeypatch.setattr(
        suite_queue.Queue,
        "_build_template",
        lambda self, name, *args: built.append(name),
    )
    reader, writer = os.pipe()
    try:
        assert suite_queue._fork_builder(reader) == 0
    finally:
        os.close(writer)
    assert built == ["vf1"]


@pytest.fixture
def socket_dir():
    """A directory short enough for a Unix socket path: pytest's own is
    too long on macOS, where the limit is 104 bytes."""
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
    for _ in range(50):
        if not first.exists() and not second.exists():
            break
        time.sleep(0.01)
    assert not first.exists()
    assert not second.exists()


@pytest.mark.parametrize(
    ("ping_was", "params", "behind_s", "stepped"),
    [
        ("", {}, 86400, True),
        ("5", {}, 86400, True),
        ("5", {}, -3, False),
        ("5", {"evict_multiplier": "3"}, 86400, False),
    ],
)
def test_worker_clock_step_outlives_no_export_deadline(
    tmp_path, monkeypatch, ping_was, params, behind_s, stepped
):
    lustre = tmp_path / "fs/lustre"
    lustre.mkdir(parents=True)
    ping = lustre / "ping_interval"
    ping.write_text("1")
    for name, value in params.items():
        (lustre / name).write_text(value)
    floor = tmp_path / "module/ptlrpc/parameters/ldlm_enqueue_min"
    floor.parent.mkdir(parents=True)
    floor.write_text("100\n")
    steps, slept = [], []
    monkeypatch.setattr(time, "time_ns", lambda: 1000)
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setattr(
        time,
        "clock_settime_ns",
        lambda clock, ns: steps.append((clock, ns, floor.read_text())),
    )
    behind = behind_s * 10**9
    monkeypatch.setattr(sys, "argv", ["-", str(behind), ping_was])
    exec(vm_fork._CLOCK.replace("/sys/", f"{tmp_path}/"), {})
    held = "86501" if ping_was else "100\n"
    want = [(time.CLOCK_REALTIME, 1000 + behind, held)] if stepped else []
    assert steps == want
    assert bool(slept) == bool(ping_was and not params)
    assert floor.read_text() == "100\n"
    assert ping.read_text() == (ping_was or "1")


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
        vm_fork.fork_net, "network", lambda: contextlib.nullcontext(tmp_path)
    )
    monkeypatch.setattr(vm_fork, "_parallel", lambda vms, work: None)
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
    assert qemu_run.working_mb(vm) == 780
    template = vm_fork.Template(tmp_path, [vm], [1200], 1, {})
    monkeypatch.setattr(mem_packing, "pss_mb", lambda pid: 300)
    template.measure_workers([vm])
    assert template.working_mb == 600
    assert VMInfo.load(vm.name).fork_mb == 600
