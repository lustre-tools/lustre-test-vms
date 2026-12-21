import pytest

from ltvm_pkg import (
    mem_packing,
    qemu_run,
    suite_fork,
    suite_queue,
    vm_fork,
    vm_state,
)
from ltvm_pkg.vm_net import ssh_endpoint
from ltvm_pkg.vm_state import VMInfo


@pytest.mark.parametrize(
    "helper",
    [
        "reset_guest() {\n\treboot\n}\n",
        "reset_guest() { echo $#; reboot; }\n",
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
    spec, job = {"kind": "single"}, {"suite": "sanity"}
    real = suite_fork.inputs({"lustre_tree": str(tree)}, spec, job, [], [])
    linked = suite_fork.inputs({"lustre_tree": str(symlink)}, spec, job, [], [])
    assert linked["staging"] == real["staging"]


def test_last_worker_releases_template_after_queued_jobs(tmp_path):
    job = {"fork_group": "sanity", "state": "pending"}
    queue = suite_queue.Queue(
        tmp_path, {"config": {}, "jobs": [job]}, suite_queue.Ops({}, tmp_path)
    )
    directory = tmp_path / "template"
    directory.mkdir()
    vm = VMInfo("vf1", "10.77.0.15")
    saved = vm_fork.Template(directory, vm, 500, 1, {}, references=2)
    queue.templates["key"] = saved
    queue.template_groups["key"] = "sanity"

    queue.release_fork("key")
    assert directory.is_dir()
    queue.release_fork("key")
    assert directory.is_dir()
    assert saved.references == 0
    saved.references += 1
    job["state"] = "done"
    queue.release_fork("key")
    assert not directory.exists()
    assert "key" not in queue.templates


def test_failed_save_never_publishes_template(tmp_path, monkeypatch):
    partial = tmp_path / "partial"
    partial.mkdir()
    final = tmp_path / "ready"
    vm = VMInfo("vf1", "10.77.0.15")
    monkeypatch.setattr(vm_fork, "_quiesce", lambda vm: None)
    monkeypatch.setattr(vm_fork, "_ignore_shared", lambda vm: None)
    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "pause_all", lambda vms: None)

    def fail(vm, path, **opts):
        path.write_bytes(b"incomplete")
        raise RuntimeError("migration failed")

    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "save_ram", fail)
    with pytest.raises(RuntimeError, match="migration failed"):
        vm_fork.freeze(vm, partial, final, {}, "", 0)
    assert not final.exists()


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
    template = vm_fork.Template(tmp_path, vm, 1200, 1, {})
    monkeypatch.setattr(mem_packing, "pss_mb", lambda pid: 300)
    template.measure_worker(vm)
    assert template.working_mb == 600
    assert VMInfo.load(vm.name).fork_mb == 600
