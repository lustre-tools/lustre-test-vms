"""Memory snapshots: manifest, disks, refusals and the sequence around
the QMP layer (which tests/test_mem_snapshot_qmp.py covers)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import launch_hold, qemu_run, vm_state, whpx_snapshot
from ltvm_pkg import mem_snapshot as ms
from ltvm_pkg import mem_snapshot_qmp as qmp
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import ClusterInfo, VMInfo
from tests.conftest import _returns

GB = 1024**3


@pytest.fixture
def vmdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    overlays = tmp_path / "overlays"
    sockets = tmp_path / "sockets"
    overlays.mkdir()
    sockets.mkdir()
    monkeypatch.setattr(vm_state, "OVERLAYS", overlays)
    monkeypatch.setattr(vm_state, "SOCKETS", sockets)
    monkeypatch.setenv("LTVM_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    monkeypatch.setattr(ms, "qemu_build", lambda arch: "QEMU emulator 9.2.2")
    monkeypatch.setattr(ms, "is_macos", lambda: False)
    monkeypatch.setattr("ltvm_pkg.page_reporting.is_macos", lambda: False)
    monkeypatch.setattr("ltvm_pkg.admission._cluster_nodes", lambda: set())
    monkeypatch.setattr("ltvm_pkg.rootless.ready", lambda: True)
    monkeypatch.setattr(ms.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ms, "run_state", lambda vm: "running")
    monkeypatch.setattr(
        ms, "_version_problems", lambda vms, effective, builds=None: []
    )
    monkeypatch.setattr("ltvm_pkg.image_store.check_backing", lambda vm: None)
    monkeypatch.setattr("ltvm_pkg.kernel_store.check_kernel", lambda vm: None)
    # These hosts are Linux, and GNU cp's options are not on a Mac; one
    # test below runs the real copy, with this machine's.
    monkeypatch.setattr(
        ms, "_copy", lambda src, dst, sparse: copyfile(src, dst)
    )
    return tmp_path


def _vm(name: str, *, disks: int = 0, **kw: Any) -> VMInfo:
    vm = VMInfo(name=name, ip="192.168.100.5", mem=256, ost_disks=disks, **kw)
    vm.save()
    vm.overlay_path.write_bytes(b"qcow2")
    for p in vm.disk_paths():
        p.write_bytes(b"blocks of " + name.encode())
    return vm


class FakeQmp:
    """Stands in for mem_snapshot_qmp: records the sequence, writes RAM."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.fail: dict[str, Exception] = {}
        for name in (
            "pause_all",
            "resume_all",
            "root_snapshot_create",
            "root_snapshot_delete",
            "save_all",
            "load_all",
            "mapped_ram_supported",
        ):
            monkeypatch.setattr(qmp, name, getattr(self, name))

    def _note(self, what: str, arg: Any) -> None:
        self.calls.append((what, arg))
        if what in self.fail:
            raise self.fail[what]

    def pause_all(self, vms: list[VMInfo]) -> None:
        self._note("pause", sorted(v.name for v in vms))

    def resume_all(self, vms: list[VMInfo]) -> None:
        self._note("resume", sorted(v.name for v in vms))

    def root_snapshot_create(self, vm: VMInfo, tag: str) -> None:
        self._note("root", (vm.name, tag))

    def root_snapshot_delete(self, vm: VMInfo, tag: str) -> None:
        self._note("root-delete", (vm.name, tag))

    def mapped_ram_supported(self, vm: VMInfo) -> bool:
        return True

    def save_all(
        self, vms: list[VMInfo], paths: dict[str, Path], **kw: Any
    ) -> dict[str, int]:
        self._note("save", sorted(paths))
        for p in paths.values():
            p.write_bytes(b"ram" * 10)
        return {n: 30 for n in paths}

    def load_all(
        self, vms: list[VMInfo], paths: dict[str, Path], **kw: Any
    ) -> None:
        self._note("load", sorted(paths))
        assert kw["mapped_ram"] is True
        for p in paths.values():
            assert p.read_bytes() == b"ram" * 10

    def order(self) -> list[str]:
        return [c[0] for c in self.calls]


@pytest.fixture
def fake(vmdir: Path, monkeypatch: pytest.MonkeyPatch) -> FakeQmp:
    monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
    return FakeQmp(monkeypatch)


def _snap(vms: list[VMInfo], tag: str = "mounted", **kw: Any) -> dict:
    return ms.create(
        ms.CLUSTER, "co1", vms, tag, floor=0, log=lambda m: None, **kw
    )


# -- configuration ---------------------------------------------------------


class TestConfig:
    def test_volatile_fields_are_not_compared(self, vmdir: Path) -> None:
        vm = _vm("co1-a")
        saved = ms.config_of(vm)
        vm.pid = 4242
        vm.last_boot = 99
        vm.build_path = "/elsewhere"
        assert ms.config_changes(saved, vm) == []
        assert "pid" not in saved and "mem" in saved

    def test_a_resized_vm_is_named(self, vmdir: Path) -> None:
        vm = _vm("co1-a")
        saved = ms.config_of(vm)
        vm.mem = 4096
        assert ms.config_changes(saved, vm) == ["mem: 256 -> 4096"]

    def test_nics_compare_as_specs(self, vmdir: Path) -> None:
        vm = _vm("co1-a", nics=[NicSpec.parse("tcp")])
        saved = json.loads(json.dumps(ms.config_of(vm)))
        assert ms.config_changes(saved, vm) == []
        vm.nics = [NicSpec.parse("tcp"), NicSpec.parse("tcp")]
        assert len(ms.config_changes(saved, vm)) == 1

    def test_a_field_newer_than_the_snapshot_passes_at_its_default(
        self, vmdir: Path
    ) -> None:
        vm = _vm("co1-a")
        saved = ms.config_of(vm)
        del saved["disk_cache"]
        assert ms.config_changes(saved, vm) == []
        vm.disk_cache = "none"
        assert ms.config_changes(saved, vm) == ["disk_cache: None -> 'none'"]


class TestTags:
    @pytest.mark.parametrize("tag", ["mounted", "a.b-c_1", "9"])
    def test_good(self, tag: str) -> None:
        ms.check_tag(tag)

    @pytest.mark.parametrize("tag", ["", "../x", "a/b", ".hidden", "x" * 65])
    def test_bad(self, tag: str) -> None:
        with pytest.raises(ms.SnapshotError):
            ms.check_tag(tag)


# -- refusals ----------------------------------------------------------------


class TestRefusals:
    def test_devices_that_cannot_be_saved(self, vmdir: Path) -> None:
        vm = _vm("co1-a", p2pmem="64M", nvme_sizes=[GB])
        why = " ".join(ms.unsupported(vm))
        for word in ("p2pmem", "NVMe"):
            assert word in why

    def test_shmrdmad_devices_need_a_daemon_that_saves_them(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import shmlink

        nics = [NicSpec.parse("shmnet"), NicSpec.parse("shmrdma:net=o2ib1")]
        vm = _vm("co1-a", shmrdma="auto", nics=nics)
        assert ms.unsupported(vm) == []
        blocked: list[str] = []
        faults: dict[str, dict[str, str]] = {}
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
        monkeypatch.setattr(ms, "run_state", lambda vm: "running")
        monkeypatch.setattr(ms.qmp, "migration_blockers", lambda vm: blocked)
        monkeypatch.setattr(shmlink, "rules", lambda vm: faults)
        assert ms.refusals([vm], single=False) == []
        blocked.append("vhost-user backend lacks VHOST_F_LOG_ALL")
        (why,) = ms.refusals([vm], single=False)
        assert "cannot save its devices" in why and blocked[0] in why
        blocked.clear()
        faults["eth1"] = {"down": "1"}
        (why,) = ms.refusals([vm], single=False)
        assert "eth1 has a link fault" in why

    def test_the_daemon_state_format_must_match(self, vmdir: Path) -> None:
        from ltvm_pkg import shmrdma

        src = (shmrdma.SRC_DIR / "daemon" / "state.c").read_text()
        assert f"#define ST_FORMAT\t{shmrdma.STATE_FORMAT}\t" in src
        vm = _vm("co1-a", nics=[NicSpec.parse("shmrdma:net=o2ib1")])
        assert ms.effective_of(vm)["shmrdmad_state"] == shmrdma.STATE_FORMAT
        # a shmnet NIC's state is all in QEMU
        vm = _vm("co1-a", nics=[NicSpec.parse("shmnet")])
        assert "shmrdmad_state" not in ms.effective_of(vm)

    def test_a_plain_vm_has_nothing_against_it(self, vmdir: Path) -> None:
        assert ms.unsupported(_vm("co1-a", nics=[NicSpec.parse("tcp")])) == []

    def test_stopped_nodes(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: False)
        assert ms.refusals([_vm("co1-a")], single=False) == [
            "co1-a: not running"
        ]

    def test_a_cluster_member_alone(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
        monkeypatch.setattr(
            "ltvm_pkg.admission._cluster_nodes", lambda: {"co1-a"}
        )
        (why,) = ms.refusals([_vm("co1-a")], single=True)
        assert "cluster snapshot" in why

    def test_a_partner_outside_the_snapshot(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
        partner = _vm("co1-b", disks_from="co1-a")
        assert any("co1-a" in w for w in ms.refusals([partner], single=False))
        primary = _vm("co1-a", disks=1, share_disks=True)
        assert ms.refusals([primary, partner], single=False) == []

    def test_macos(self, vmdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: True)
        monkeypatch.setattr(ms, "is_macos", lambda: True)
        vm = _vm("co1-a")
        assert ms.refusals([vm], single=True) == []
        vm.nesting = True
        (why,) = ms.refusals([vm], single=True)
        assert "--nesting on macOS" in why

    @pytest.mark.parametrize("can", [True, False])
    def test_a_mac_qemu_that_would_abort(
        self, monkeypatch: pytest.MonkeyPatch, can: bool
    ) -> None:
        vm = VMInfo(name="co1-a", ip="", pid=7, arch="aarch64", kdump=True)
        monkeypatch.setattr(ms, "is_macos", lambda: True)
        monkeypatch.setattr(ms.processes, "argv", lambda _pid: [])
        monkeypatch.setattr("ltvm_pkg.qemu_run.can_save_gic", lambda _vm: can)
        effective = {vm.name: ms.effective_of(vm)}
        got = ms._version_problems([vm], effective, {vm.arch: "unknown"})
        assert ["would abort while it is saved" in w for w in got] == (
            [] if can else [True]
        )


def test_a_shared_disk_is_saved_once_under_its_owner(vmdir: Path) -> None:
    primary = _vm("co1-a", disks=2, share_disks=True)
    partner = _vm("co1-b", disks_from="co1-a")
    other = _vm("co1-c", disks=1)
    got = ms.data_disks([primary, partner, other])
    assert [(o, p.name) for o, p in got] == [
        ("co1-a", "co1-a-disk1.img"),
        ("co1-a", "co1-a-disk2.img"),
        ("co1-c", "co1-c-disk1.img"),
    ]


def test_nvme_disks_are_saved_with_the_others(vmdir: Path) -> None:
    primary = _vm("co1-a", disks=1, share_disks=True)
    partner = _vm("co1-b", disks_from="co1-a", nvme_sizes=[GB])
    got = ms.data_disks([primary, partner])
    assert [p.name for _o, p in got] == ["co1-a-disk1.img", "co1-b-nvme0.img"]


@pytest.mark.parametrize(
    "build,refused",
    [
        ("QEMU emulator version 9.2.2", True),
        ("QEMU emulator version 11.0.1", True),
        ("QEMU emulator version 11.1.0", False),
        ("unknown (no such file)", True),
    ],
)
def test_nvme_needs_a_qemu_that_saves_it(
    vmdir: Path, monkeypatch: pytest.MonkeyPatch, build: str, refused: bool
) -> None:
    monkeypatch.setattr(ms, "qemu_build", lambda arch: build)
    vm = _vm("co1-a", nvme_sizes=[GB])
    assert bool(ms.unsupported(vm)) == refused
    vm.ost_pi = "type1"
    assert "--ost-pi" in ms.unsupported(vm)[0]


V9 = "QEMU emulator version 9.2.2"
V11 = "QEMU emulator version 11.2.0"


@pytest.mark.parametrize(
    "machine,built,running,problem",
    [
        ("", V9, V9, None),
        ("", V9, V11, "made before ltvm recorded"),
        ("pc-q35-9.2", V9, V11, None),
        ("pc-q35-9.2", V9, V9 + " (Debian 1:9.2.2)", None),
        ("pc-q35-9.2", V11, V9, "newer one"),
        ("pc-q35-9.2", V9, "unknown (gone)", "newer one"),
    ],
)
def test_which_qemu_may_load_a_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    machine: str,
    built: str,
    running: str,
    problem: str | None,
) -> None:
    types = {"pc-q35-9.2": True}
    monkeypatch.setattr("ltvm_pkg.qemu_run.machine_types", lambda _bin: types)
    vm = VMInfo(name="co1-a", ip="192.168.100.5", machine=machine)
    got = ms._qemu_problem(built, running, [vm])
    assert got is None if problem is None else problem in (got or "")
    if machine and problem is None:
        types.clear()
        got = ms._qemu_problem(built, V11, [vm])
        assert "has no machine type" in (got or "")


def test_a_host_node_binding_must_match(
    vmdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vm = VMInfo(name="co1-a", ip="", machine="pc-q35-9.2", host_node=0)
    monkeypatch.setattr("ltvm_pkg.qemu_run.qemu_binds_numa", lambda _b: True)
    assert ms.effective_of(vm)["bound_node"] == 0
    monkeypatch.setattr("ltvm_pkg.qemu_run.qemu_binds_numa", lambda _b: False)
    assert ms.effective_of(vm)["bound_node"] == -1
    vm.host_node = -1
    assert "bound_node" not in ms.effective_of(vm)


@pytest.mark.parametrize("ran_bound", [True, False])
@pytest.mark.parametrize("binds", [True, False])
def test_a_vm_whose_qemu_binds_otherwise_is_not_saved(
    monkeypatch: pytest.MonkeyPatch, ran_bound: bool, binds: bool
) -> None:
    """The RAM's name in the stream follows the binding, and a rebuilt
    package of the same QEMU version may bind where the last did not."""
    vm = VMInfo(name="co1-a", ip="", pid=7, machine="pc-q35-11.2", host_node=0)
    vm.kdump = True
    monkeypatch.setattr("ltvm_pkg.qemu_run.qemu_binds_numa", lambda _b: binds)
    ram = "memory-backend-ram,id=ram0,size=1M" + (
        ",host-nodes=0,policy=bind" if ran_bound else ""
    )
    argv = ["qemu", "-machine", qemu_run.machine_for(vm), "-object", ram]
    monkeypatch.setattr(ms, "is_macos", lambda: False)
    monkeypatch.setattr(
        ms.processes, "argv", lambda _pid: [a.encode() for a in argv]
    )
    monkeypatch.setattr(
        ms.qmp,
        "default_qmp",
        lambda *_a: {"qemu": {"major": 11, "minor": 2, "micro": 0}},
    )
    build = {vm.arch: "QEMU emulator version 11.2.0 (ltvm-11.2.0-2)"}
    got = ms._version_problems([vm], {vm.name: ms.effective_of(vm)}, build)
    assert len(got) == (ran_bound != binds)
    if got:
        assert "stop and start it first" in got[0]


def test_a_vm_an_older_ltvm_started_is_not_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = VMInfo(name="co1-a", ip="", pid=7, machine="pc-q35-9.2", kdump=True)
    argv: list[bytes] = []
    monkeypatch.setattr(ms, "is_macos", lambda: False)
    monkeypatch.setattr(ms.processes, "argv", lambda _pid: argv)
    for extra in ("", ",mem-merge=off"):
        machine = qemu_run.machine_for(vm) + extra
        argv = [b"qemu", b"-machine", machine.encode(), b"-m", b"1"]
        assert ms._runs_recorded_machine(vm)
    argv = [b"qemu", b"-machine", b"q35,accel=kvm"]
    (why,) = ms._version_problems([vm], {vm.name: ms.effective_of(vm)})
    assert "was not started with machine type pc-q35-9.2" in why


# -- create ------------------------------------------------------------------


class TestCreate:
    def test_pauses_saves_in_order_and_resumes(self, fake: FakeQmp) -> None:
        vms = [_vm("co1-a", disks=1), _vm("co1-b")]
        m = _snap(vms)
        # Root snapshots before the RAM save: a completed migration
        # inactivates the source's disks.
        assert fake.order() == ["pause", "root", "root", "save", "resume"]
        d = ms.snapshot_dir(ms.CLUSTER, "co1", "mounted")
        assert (d / "manifest.json").is_file()
        assert (d / "co1-a-disk1.img").read_bytes() == b"blocks of co1-a"
        assert not d.with_name("mounted.partial").exists()
        assert m["root_id"].startswith("mounted.")
        assert m["root_snapshot"] == "ltvm-mem." + m["root_id"]
        assert {t for w, t in fake.calls if w == "root"} == {
            ("co1-a", m["root_id"]),
            ("co1-b", m["root_id"]),
        }
        assert m["nodes"]["co1-a"]["ram_bytes"] == 30
        assert m["qemu"] == {"x86_64": "QEMU emulator 9.2.2"}

    def test_two_snapshots_never_share_a_root_name(self, fake: FakeQmp) -> None:
        vms = [_vm("co1-a")]
        first = _snap(vms, "t")
        ms.delete(ms.CLUSTER, "co1", "t")
        assert _snap(vms, "t")["root_id"] != first["root_id"]

    def test_a_failed_save_resumes_and_leaves_nothing(
        self, fake: FakeQmp
    ) -> None:
        vms = [_vm("co1-a", disks=1)]
        fake.fail["save"] = qmp.SnapshotQmpError({"co1-a": "disk full"})
        with pytest.raises(ms.SnapshotError, match="disk full"):
            _snap(vms)
        assert fake.order() == [
            "pause",
            "root",
            "save",
            "resume",
            "root-delete",
        ]
        assert not ms.scope_dir(ms.CLUSTER, "co1").joinpath("mounted").exists()
        assert list(ms.scope_dir(ms.CLUSTER, "co1").iterdir()) == []

    @pytest.mark.parametrize(
        ("step", "resumes"),
        [("pause", False), ("root", True), ("save", True), ("finish", True)],
    )
    def test_a_failed_whpx_save_drops_its_staged_files(
        self,
        fake: FakeQmp,
        monkeypatch: pytest.MonkeyPatch,
        vmdir: Path,
        step: str,
        resumes: bool,
    ) -> None:
        events = []

        class Stage:
            def __init__(self, ram: dict[str, Path]) -> None:
                self.paths = {n: vmdir / p.name for n, p in ram.items()}

            def finish(self, timings: dict[str, float]) -> None:
                assert fake.order()[-1] == "resume"
                events.append("finish")
                raise ms.SnapshotError("copy failed")

            def abort(self) -> None:
                events.append("abort")

        monkeypatch.setattr(ms.whpx, "overlays", lambda: vm_state.OVERLAYS)
        monkeypatch.setattr(ms, "effective_of", lambda vm: {})
        monkeypatch.setattr(ms, "unsupported", lambda vm: [])
        monkeypatch.setattr(
            ms, "scope_dir", lambda kind, name, backend="": vmdir / "scope"
        )
        monkeypatch.setattr(ms.whpx, "qemu_build_id", lambda: "id")
        monkeypatch.setattr(whpx_snapshot, "bundle_problems", lambda b, i: [])
        monkeypatch.setattr(
            whpx_snapshot, "stage_save", lambda vms, ram, floor: Stage(ram)
        )
        if step != "finish":
            fake.fail[step] = qmp.SnapshotQmpError({"co1-a": "broken"})
        with pytest.raises(ms.SnapshotError, match="broken|copy failed"):
            _snap([_vm("co1-a", backend="whpx")])
        assert events[-1] == "abort"
        assert ("finish" in events) == (step == "finish")
        assert ("resume" in fake.order()) == resumes
        assert ("root-delete" in fake.order()) == (step in ("save", "finish"))
        assert list((vmdir / "scope").iterdir()) == []

    def test_a_failed_pause_leaves_nothing(self, fake: FakeQmp) -> None:
        fake.fail["pause"] = qmp.SnapshotQmpError({"co1-a": "no reply"})
        with pytest.raises(ms.SnapshotError, match="could not pause"):
            _snap([_vm("co1-a")])
        assert list(ms.scope_dir(ms.CLUSTER, "co1").iterdir()) == []

    @pytest.mark.parametrize("step", ["pause", "resume"])
    def test_an_interrupted_pause_or_resume_leaves_no_guest_paused(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch, step: str
    ) -> None:
        interrupted = getattr(fake, f"{step}_all")

        def interrupt(vms: list[VMInfo]) -> None:
            monkeypatch.setattr(qmp, f"{step}_all", interrupted)
            raise KeyboardInterrupt

        monkeypatch.setattr(qmp, f"{step}_all", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _snap([_vm("co1-a", disks=1)])
        assert "resume" in fake.order()
        assert list(ms.scope_dir(ms.CLUSTER, "co1").iterdir()) == []

    def test_a_node_that_will_not_resume_keeps_the_snapshot(
        self, fake: FakeQmp
    ) -> None:
        fake.fail["resume"] = qmp.SnapshotQmpError({"co1-a": "io-error"})
        with pytest.raises(ms.SnapshotError, match="stay paused"):
            _snap([_vm("co1-a")])
        (got,) = ms.list_snapshots(ms.CLUSTER, "co1")
        assert got["tag"] == "mounted"

    def test_refuses_an_existing_tag(self, fake: FakeQmp) -> None:
        vms = [_vm("co1-a")]
        _snap(vms)
        with pytest.raises(ms.SnapshotError, match="delete it first"):
            _snap(vms)

    def test_a_tag_made_meanwhile_is_refused_before_the_pause(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        final = ms.snapshot_dir(ms.CLUSTER, "co1", "mounted")
        monkeypatch.setattr(
            ms, "_space_problem", lambda *a: final.mkdir(parents=True)
        )
        with pytest.raises(ms.SnapshotError, match="already exists"):
            _snap([_vm("co1-a")])
        assert fake.calls == []

    def test_records_the_host_as_it_was_before_the_save(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ltvm install or a changed ltvm.conf during the save."""
        save = qmp.save_all

        def save_all(*args: Any, **kw: Any) -> dict[str, int]:
            monkeypatch.setattr(ms, "qemu_build", lambda arch: "QEMU 11.2.0")
            monkeypatch.setattr(ms, "effective_of", lambda vm: {"new": 1})
            return save(*args, **kw)

        monkeypatch.setattr(qmp, "save_all", save_all)
        before = ms.effective_of(vm := _vm("co1-a"))
        m = _snap([vm])
        assert m["qemu"] == {"x86_64": "QEMU emulator 9.2.2"}
        assert m["nodes"]["co1-a"]["effective"] == before

    def test_refuses_short_of_space(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ms.disk_floor, "free_bytes", lambda path, statvfs=None: GB
        )
        with pytest.raises(ms.SnapshotError, match="not enough space"):
            ms.create(
                ms.CLUSTER, "co1", [_vm("co1-a")], "t", floor=GB, log=print
            )
        assert fake.calls == []

    def test_refuses_while_a_deploy_runs(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import vm_claim

        def busy(vm: str, **kw: Any) -> Any:
            raise vm_claim.DeployInProgress(f"another deploy to {vm}")

        monkeypatch.setattr(vm_claim, "deploy_lock", busy)
        with pytest.raises(ms.SnapshotError, match="deploy to co1-a"):
            _snap([_vm("co1-a")])
        assert fake.calls == []


# -- restore -----------------------------------------------------------------


class Host:
    """kill_qemu, launch_qemu and qemu-img, recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tags: set[str]) -> None:
        self.calls: list[tuple[str, str]] = []
        self.tags = tags
        self.killed: set[str] = set()
        self.kept: dict[str, bool] = {}
        monkeypatch.setattr(
            "ltvm_pkg.qemu_run.is_running",
            lambda vm: vm.name not in self.killed,
        )
        monkeypatch.setattr("ltvm_pkg.qemu_run.kill_qemu", self.kill)
        monkeypatch.setattr("ltvm_pkg.vm_launch.launch_qemu", self.launch)
        monkeypatch.setattr(ms, "overlay_tags", lambda vm: self.tags)
        monkeypatch.setattr(ms, "_qemu_img", self.qemu_img)
        self.deployed: dict[str, tuple] = {}

        def deploy(vm: VMInfo, *what: Any) -> None:
            *deployed, settings = what
            assert not settings
            self.deployed[vm.name] = tuple(deployed)

        monkeypatch.setattr(VMInfo, "update_deploy", deploy)

    def kill(self, vm: VMInfo) -> None:
        self.calls.append(("kill", vm.name))
        self.killed.add(vm.name)

    def launch(
        self,
        vm: VMInfo,
        *,
        wait_seconds: int,
        incoming: bool,
        plans: Any = None,
        kept: bool = False,
    ) -> None:
        assert incoming
        assert launch_hold.held(vm.name) == kept
        self.kept[vm.name] = kept
        self.calls.append(("launch", vm.name))
        self.killed.discard(vm.name)

    def qemu_img(self, args: list[str]) -> Any:
        self.calls.append(("qemu-img", " ".join(args[:3])))
        return type("R", (), {"returncode": 0, "stderr": ""})()


class TestRestore:
    def _setup(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[list[VMInfo], dict, Host]:
        vms = [
            _vm("co1-a", disks=1, build_path="/tree", setup_source="original"),
            _vm("co1-b"),
        ]
        m = _snap(vms)
        fake.calls.clear()
        return vms, m, Host(monkeypatch, {m["root_snapshot"]})

    def test_puts_everything_back_and_resumes_together(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, m, host = self._setup(fake, monkeypatch)
        disk = vms[0].disk_path(1)
        disk.write_bytes(b"written after the snapshot")
        vms[0].build_path = "/newer"
        manifest = ms.load_manifest(ms.CLUSTER, "co1", "mounted")
        timings = ms.restore(manifest, vms, log=lambda msg: None)
        assert disk.read_bytes() == b"blocks of co1-a"
        assert [c[0] for c in host.calls[:2]] == ["kill", "kill"]
        assert ("qemu-img", f"snapshot -a {m['root_snapshot']}") in host.calls
        assert [c for c in host.calls if c[0] == "launch"] == [
            ("launch", "co1-a"),
            ("launch", "co1-b"),
        ]
        assert fake.order() == ["load", "resume"]
        assert host.deployed["co1-a"][1] == "/tree"
        assert host.deployed["co1-a"][3] == "original"
        assert "total_s" in timings

    def test_restores_again_from_the_same_snapshot(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, _m, _host = self._setup(fake, monkeypatch)
        manifest = ms.load_manifest(ms.CLUSTER, "co1", "mounted")
        for n in range(2):
            vms[0].disk_path(1).write_bytes(f"run {n}".encode())
            ms.restore(manifest, vms, log=lambda msg: None)
            assert vms[0].disk_path(1).read_bytes() == b"blocks of co1-a"
        d = ms.snapshot_dir(ms.CLUSTER, "co1", "mounted")
        assert (d / "co1-a.ram").is_file()

    def test_the_running_nodes_keep_their_room(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, _m, host = self._setup(fake, monkeypatch)
        host.killed.add("co1-b")
        manifest = ms.load_manifest(ms.CLUSTER, "co1", "mounted")
        ms.restore(manifest, vms, log=lambda msg: None)
        assert host.kept == {"co1-a": True, "co1-b": False}
        assert not launch_hold.held("co1-a")

    def test_a_changed_node_is_refused_before_anything_stops(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, _m, host = self._setup(fake, monkeypatch)
        vms[1].vcpus = 8
        manifest = ms.load_manifest(ms.CLUSTER, "co1", "mounted")
        with pytest.raises(ms.SnapshotError, match="co1-b: vcpus: 2 -> 8"):
            ms.restore(manifest, vms)
        assert host.calls == [] and fake.calls == []

    def test_missing_whpx_prerequisite_preserves_guest_and_disk(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, manifest, host = self._setup(fake, monkeypatch)
        disk = vms[0].disk_path(1)
        disk.write_bytes(b"after snapshot")
        vms[0].backend = "whpx"
        monkeypatch.setattr(ms.whpx, "host_problem", lambda: "needs openssl")
        monkeypatch.setattr(ms, "restore_problems", lambda *a, **kw: [])
        with pytest.raises(
            ms.SnapshotError, match="prerequisites failed: needs openssl"
        ):
            ms.restore(manifest, vms)
        assert host.calls == [] and fake.calls == []
        assert disk.read_bytes() == b"after snapshot"

    @pytest.mark.parametrize("released_mb", [60, 80])
    def test_whpx_restore_checks_aggregate_backing_before_disk_rollback(
        self,
        fake: FakeQmp,
        monkeypatch: pytest.MonkeyPatch,
        vmdir: Path,
        released_mb: int,
    ) -> None:
        vms, manifest, host = self._setup(fake, monkeypatch)
        disk = vms[0].disk_path(1)
        disk.write_bytes(b"after snapshot")
        # Both launch paths are on the same volume. Each VM alone fits
        # before stopping, but both fit only if enough is actually freed.
        paths = (vmdir / "ram-a", vmdir / "ram-b")
        for path in paths:
            path.mkdir()
        plans = {
            vm.name: SimpleNamespace(ram_dir=path)
            for vm, path in zip(vms, paths, strict=True)
        }
        for vm in vms:
            vm.backend = "whpx"
            manifest["nodes"][vm.name]["config"]["backend"] = "whpx"
        for name, value in {
            "overlays": vm_state.OVERLAYS,
            "file_ram_dir": None,
            "host_problem": None,
            "ensure_qemu": None,
            "qemu_tls_problem": None,
        }.items():
            monkeypatch.setattr(ms.whpx, name, _returns(value))
        monkeypatch.setattr(ms.whpx, "win_path", str)
        monkeypatch.setattr(whpx_snapshot, "_prepare_launches", lambda _: plans)
        probes = []

        def usage(path: Path) -> Any:
            assert disk.read_bytes() == b"after snapshot"
            assert all(op == "kill" for op, _ in host.calls)
            probes.append(path)
            free_mb = 450 + (released_mb if vms[0].name in host.killed else 0)
            return SimpleNamespace(free=free_mb << 20, total=64 * GB)

        monkeypatch.setattr(ms.whpx.shutil, "disk_usage", usage)
        if released_mb == 60:
            with pytest.raises(
                ms.SnapshotError, match=r"510 MiB free.*514 MiB"
            ):
                ms.restore(manifest, vms)
            assert fake.calls == []
            assert disk.read_bytes() == b"after snapshot"
        else:
            ms.restore(manifest, vms, log=lambda _: None)
            assert disk.read_bytes() == b"blocks of co1-a"
        assert set(host.killed) == (
            {vm.name for vm in vms} if released_mb == 60 else set()
        )
        assert probes == [paths[0]]

    def test_restore_compares_build_id_with_same_package_version(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, manifest, _host = self._setup(fake, monkeypatch)
        manifest["whpx_build_id"] = "first"
        monkeypatch.setattr(ms.whpx, "qemu_build_id", lambda: "second")
        problems = ms.restore_problems(manifest, vms)
        assert problems == [
            "Windows QEMU build-id changed since the snapshot: first -> second"
        ]

    def test_restore_compares_effective_crash_policy(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import host_dump

        monkeypatch.setattr(host_dump, "site_kdump", lambda: False)
        vms, manifest, host = self._setup(fake, monkeypatch)
        assert manifest["nodes"][vms[0].name]["effective"]["kdump"] is False
        monkeypatch.setattr(host_dump, "site_kdump", lambda: True)
        with pytest.raises(
            ms.SnapshotError, match="kdump is True.*False at the snapshot"
        ):
            ms.restore(manifest, vms)
        assert host.calls == [] and fake.calls == []

    @pytest.mark.parametrize(
        ("saved", "current", "compatible"),
        [
            ("q35,memory-backend=pc.ram", "q35", True),
            ("q35", "q35,memory-backend=pc.ram", True),
            ("q35,accel=kvm", "q35,memory-backend=pc.ram", True),
            ("q35,memory-backend=ram0", "q35", False),
            ("q35", "virt,gic-version=max,memory-backend=mach-virt.ram", False),
            ("q35", "pc-q35-11.2,hpet=off", False),
            ("pc-q35-11.2,hpet=off", "pc-q35-11.3,hpet=off", False),
            (
                "pc-q35-11.2,hpet=off",
                "pc-q35-11.2,hpet=off,memory-backend=pc.ram",
                True,
            ),
            (
                "virt-11.2,gic-version=max,memory-backend=mach-virt.ram",
                "virt-11.2,gic-version=max",
                True,
            ),
            (
                "virt,gic-version=max,memory-backend=mach-virt.ram",
                "virt,gic-version=max",
                True,
            ),
        ],
    )
    def test_restore_compares_effective_whpx_ram_block(
        self,
        fake: FakeQmp,
        monkeypatch: pytest.MonkeyPatch,
        saved: str,
        current: str,
        compatible: bool,
    ) -> None:
        vms, manifest, _host = self._setup(fake, monkeypatch)
        vms[0].backend = "whpx"
        node = manifest["nodes"][vms[0].name]
        node["config"]["backend"] = "whpx"
        node["effective"] = {"machine": saved}
        monkeypatch.setattr(ms.whpx, "overlays", lambda: vm_state.OVERLAYS)
        monkeypatch.setattr(ms.whpx, "machine", lambda *args: current)
        problems = ms.restore_problems(manifest, vms)
        if compatible:
            assert problems == []
        else:
            assert len(problems) == 1
            assert "machine" in problems[0]

    def test_problems_are_all_named(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, m, host = self._setup(fake, monkeypatch)
        d = ms.snapshot_dir(ms.CLUSTER, "co1", "mounted")
        (d / "co1-a.ram").write_bytes(b"short")
        (d / "co1-b.ram").unlink()
        (d / "co1-a-disk1.img").unlink()
        host.tags = set()
        monkeypatch.setattr(ms, "qemu_build", lambda arch: "QEMU 10.0")
        got = "\n".join(ms.restore_problems(m, vms[:1]))
        for words in (
            "nodes co1-a, co1-b",
            "is 5 bytes",
            "has no snapshot",
            "disk copy co1-a-disk1.img is missing",
            "QEMU changed",
        ):
            assert words in got

    def test_the_cluster_node_list_must_match(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms = [_vm("co1-a")]
        cluster = ClusterInfo(
            name="co1", nodes=[{"name": "co1-a", "roles": []}]
        )
        m = _snap(vms, cluster=cluster)
        Host(monkeypatch, {m["root_snapshot"]})
        assert ms.restore_problems(m, vms, cluster=cluster) == []
        cluster.nodes.append({"name": "co1-z", "roles": []})
        assert "node list changed" in " ".join(
            ms.restore_problems(m, vms, cluster=cluster)
        )

    def test_a_failed_load_stops_the_nodes_it_started(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms, _m, host = self._setup(fake, monkeypatch)
        fake.fail["load"] = qmp.SnapshotQmpError({"co1-b": "QEMU exited"})
        manifest = ms.load_manifest(ms.CLUSTER, "co1", "mounted")
        with pytest.raises(
            ms.SnapshotError,
            match="after applying snapshot disks, the nodes are stopped",
        ):
            ms.restore(manifest, vms)
        kills = [c for c in host.calls if c[0] == "kill"]
        assert len(kills) == 4
        assert "resume" not in fake.order()


# -- list and delete ---------------------------------------------------------


class TestLifecycle:
    def test_list_shows_committed_snapshots_only(self, fake: FakeQmp) -> None:
        vms = [_vm("co1-a")]
        _snap(vms, "one")
        ms.scope_dir(ms.CLUSTER, "co1").joinpath(".two.partial").mkdir()
        (got,) = ms.list_snapshots(ms.CLUSTER, "co1")
        assert got["tag"] == "one" and got["nodes"] == ["co1-a"]
        assert "one" in ms.format_list("co1", [got])
        assert ms.list_snapshots(ms.CLUSTER, "nothing") == []

    def test_delete_removes_the_root_snapshot_too(self, fake: FakeQmp) -> None:
        vms = [_vm("co1-a")]
        m = _snap(vms)
        ms.delete(ms.CLUSTER, "co1", "mounted")
        assert ("root-delete", ("co1-a", m["root_id"])) in fake.calls
        assert ms.list_snapshots(ms.CLUSTER, "co1") == []

    def test_delete_of_a_stopped_node_uses_qemu_img(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms = [_vm("co1-a")]
        m = _snap(vms)
        host = Host(monkeypatch, {m["root_snapshot"]})
        monkeypatch.setattr("ltvm_pkg.qemu_run.is_running", lambda vm: False)
        ms.delete(ms.CLUSTER, "co1", "mounted")
        assert ("qemu-img", f"snapshot -d {m['root_snapshot']}") in host.calls

    def test_remove_scope(self, fake: FakeQmp) -> None:
        _snap([_vm("co1-a")])
        ms.remove_scope(ms.CLUSTER, "co1")
        assert not ms.scope_dir(ms.CLUSTER, "co1").exists()


# -- the disk-only commands keep out of it ---------------------------------


def test_disk_restore_refuses_a_memory_snapshots_root_tag() -> None:
    from ltvm_pkg.vm_commands import _refuse_memory_tag

    _refuse_memory_tag("plain", "restore")
    with pytest.raises(SystemExit):
        _refuse_memory_tag("ltvm-mem.mounted.abc123", "restore")
    # qemu-img reads a number as an ID first, which may be a memory
    # snapshot's root.
    with pytest.raises(SystemExit):
        _refuse_memory_tag("1", "restore")


# -- the command line --------------------------------------------------------


def _parse(*argv: str) -> Any:
    from tests.test_parser_coverage import ltvm as ltvm_mod

    return ltvm_mod.build_parser().parse_args(list(argv))


class TestCli:
    def test_cluster_snapshot_and_restore_parse(self) -> None:
        from ltvm_pkg.cli import cmd_cluster_restore, cmd_cluster_snapshot

        ns = _parse(
            "cluster", "snapshot", "co1", "mounted", "--disk-floor", "0"
        )
        assert ns.func is cmd_cluster_snapshot
        assert (ns.name, ns.tag, ns.disk_floor) == ("co1", "mounted", "0")
        ns = _parse("cluster", "snapshot", "co1", "--delete", "mounted")
        assert ns.delete == "mounted" and ns.tag is None
        ns = _parse("cluster", "restore", "co1", "mounted", "--wait", "30")
        assert ns.func is cmd_cluster_restore and ns.wait == 30

    def test_list_as_json(
        self, fake: FakeQmp, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _snap([_vm("co1-a")])
        ns = _parse("cluster", "snapshot", "co1", "--list", "--json")
        assert ns.func(ns) == 0
        (got,) = json.loads(capsys.readouterr().out)
        assert got["tag"] == "mounted"

    def test_restore_without_a_tag_lists(
        self, fake: FakeQmp, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _snap([_vm("co1-a")])
        ns = _parse("cluster", "restore", "co1")
        assert ns.func(ns) == 0
        assert "mounted" in capsys.readouterr().out

    def test_a_refusal_is_an_error_not_a_traceback(
        self,
        fake: FakeQmp,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _vm("co1-a", p2pmem="64M")
        cluster = ClusterInfo(
            name="co1", nodes=[{"name": "co1-a", "roles": []}]
        )
        monkeypatch.setattr(
            ClusterInfo, "load", staticmethod(lambda n: cluster)
        )
        monkeypatch.setattr(VMInfo, "load", staticmethod(lambda n: vm))
        ns = _parse("cluster", "snapshot", "co1", "t")
        assert ns.func(ns) == 1
        assert "p2pmem" in capsys.readouterr().err
        assert fake.calls == []

    def test_vm_memory_flags_route_to_memory_snapshots(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.cli.snapshot as cli_snap

        seen = []
        monkeypatch.setattr(
            cli_snap, "cmd_vm_snapshot_memory", lambda a: seen.append("s") or 0
        )
        monkeypatch.setattr(
            cli_snap, "cmd_vm_restore_memory", lambda a: seen.append("r") or 0
        )
        for argv in (
            ("vm", "snapshot", "co1-a", "t", "--memory"),
            ("vm", "snapshot", "co1-a", "--list"),
            ("vm", "restore", "co1-a", "t", "--memory"),
        ):
            ns = _parse(*argv)
            assert ns.func(ns) == 0
        assert seen == ["s", "s", "r"]


class TestCompletion:
    def test_cluster_and_vm_memory_tags(self, fake: FakeQmp) -> None:
        import argparse

        from ltvm_pkg import completion

        _snap([_vm("co1-a")])
        ns = argparse.Namespace(name="co1")
        assert completion.complete_mem_snapshot_tags(parsed_args=ns) == [
            "mounted"
        ]
        vm_ns = argparse.Namespace(name="co1", memory=True)
        assert completion.complete_mem_snapshot_tags(parsed_args=vm_ns) == []

    def test_disk_tags_hide_memory_roots(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import argparse
        import subprocess

        from ltvm_pkg import completion

        vm = _vm("co1-a")
        monkeypatch.setattr(VMInfo, "load", staticmethod(lambda n: vm))
        tags = ["clean", "ltvm-mem.mounted.a1b2"]
        out = json.dumps({"snapshots": [{"name": t} for t in tags]})
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""),
        )
        ns = argparse.Namespace(name="co1-a")
        assert completion.complete_snapshot_tags(parsed_args=ns) == ["clean"]


# -- checks added after review ---------------------------------------------


class TestReviewChecks:
    def test_sudo_and_classic_hosts_are_refused(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ms.os, "geteuid", lambda: 0)
        assert "sudo" in ms.host_problems()[0]
        monkeypatch.setattr(ms.os, "geteuid", lambda: 1000)
        monkeypatch.setattr("ltvm_pkg.rootless.ready", lambda: False)
        assert "without sudo" in ms.host_problems()[0]

    def test_a_paused_guest_is_not_taken_or_resumed(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ms, "run_state", lambda vm: "paused")
        with pytest.raises(ms.SnapshotError, match="reports paused"):
            _snap([_vm("co1-a")])
        assert fake.calls == []

    def test_a_tag_ending_in_partial_is_its_own_snapshot(
        self, fake: FakeQmp
    ) -> None:
        vms = [_vm("co1-a")]
        _snap(vms, "base.partial")
        _snap(vms, "base")
        tags = [s["tag"] for s in ms.list_snapshots(ms.CLUSTER, "co1")]
        assert tags == ["base", "base.partial"]

    def test_an_interrupted_snapshot_resumes_the_guests(
        self, fake: FakeQmp
    ) -> None:
        fake.fail["save"] = KeyboardInterrupt()  # type: ignore[assignment]
        with pytest.raises(KeyboardInterrupt):
            _snap([_vm("co1-a")])
        assert "resume" in fake.order()
        assert list(ms.scope_dir(ms.CLUSTER, "co1").iterdir()) == []

    def test_floor_zero_skips_the_space_check(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ms.disk_floor, "free_bytes", lambda path, statvfs=None: 0
        )
        _snap([_vm("co1-a")])

    def test_a_short_disk_copy_is_refused(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms = [_vm("co1-a", disks=1)]
        m = _snap(vms)
        Host(monkeypatch, {m["root_snapshot"]})
        d = ms.snapshot_dir(ms.CLUSTER, "co1", "mounted")
        (d / "co1-a-disk1.img").write_bytes(b"")
        assert "is 0 bytes" in " ".join(ms.restore_problems(m, vms))

    def test_disks_that_moved_are_refused(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms = [_vm("co1-a", disks=1)]
        m = _snap(vms)
        Host(monkeypatch, {m["root_snapshot"]})
        m["disks"][0]["path"] = "/old/store/co1-a-disk1.img"
        assert "data disks are now" in " ".join(ms.restore_problems(m, vms))

    def test_the_host_default_for_page_reporting_counts(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms = [_vm("co1-a")]
        m = _snap(vms)
        Host(monkeypatch, {m["root_snapshot"]})
        was = m["nodes"]["co1-a"]["effective"]["page_reporting"]
        monkeypatch.setattr(
            "ltvm_pkg.page_reporting.wanted", lambda vm: not was
        )
        assert "page_reporting" in " ".join(ms.restore_problems(m, vms))

    def test_a_manifest_in_the_wrong_place_is_refused(
        self, fake: FakeQmp
    ) -> None:
        _snap([_vm("co1-a")], "one")
        src = ms.snapshot_dir(ms.CLUSTER, "co1", "one")
        dst = ms.snapshot_dir(ms.CLUSTER, "co1", "two")
        shutil.copytree(src, dst)
        with pytest.raises(ms.SnapshotError, match="not of this snapshot"):
            ms.load_manifest(ms.CLUSTER, "co1", "two")

    def test_a_manifest_naming_a_file_elsewhere_is_refused(
        self, fake: FakeQmp
    ) -> None:
        _snap([_vm("co1-a")])
        path = ms.snapshot_dir(ms.CLUSTER, "co1", "mounted") / "manifest.json"
        m = json.loads(path.read_text())
        m["nodes"]["co1-a"]["ram"] = "../../elsewhere.ram"
        path.write_text(json.dumps(m))
        with pytest.raises(ms.SnapshotError, match="outside its directory"):
            ms.load_manifest(ms.CLUSTER, "co1", "mounted")

    def test_an_interrupted_restore_stops_every_node(
        self, fake: FakeQmp, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vms = [_vm("co1-a"), _vm("co1-b")]
        m = _snap(vms)
        host = Host(monkeypatch, {m["root_snapshot"]})
        fake.fail["load"] = KeyboardInterrupt()  # type: ignore[assignment]
        with pytest.raises(KeyboardInterrupt):
            ms.restore(ms.load_manifest(ms.CLUSTER, "co1", "mounted"), vms)
        assert host.killed == {"co1-a", "co1-b"}

    def test_a_failed_root_delete_keeps_the_snapshot(
        self, fake: FakeQmp
    ) -> None:
        _snap([_vm("co1-a")])
        fake.fail["root-delete"] = RuntimeError("image is locked")
        with pytest.raises(ms.SnapshotError, match="kept snapshot"):
            ms.delete(ms.CLUSTER, "co1", "mounted")
        assert ms.snapshot_dir(ms.CLUSTER, "co1", "mounted").is_dir()

    def test_delete_skips_a_node_destroyed_since(self, fake: FakeQmp) -> None:
        vm = _vm("co1-a")
        _snap([vm])
        vm.info_path.unlink()
        ms.delete(ms.CLUSTER, "co1", "mounted")
        assert ms.list_snapshots(ms.CLUSTER, "co1") == []

    def test_running_qemu_older_than_installed(
        self, vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.undo()
        monkeypatch.setattr(ms, "is_macos", lambda: False)
        monkeypatch.setattr(
            ms, "qemu_build", lambda arch: "QEMU emulator version 9.2.2"
        )
        monkeypatch.setattr(
            qmp,
            "default_qmp",
            lambda vm, cmd, args=None, timeout=5.0: {
                "qemu": {"major": 9, "minor": 1, "micro": 0}
            },
        )
        vm = VMInfo(name="co1-a", ip="192.168.100.5")
        effective = {vm.name: ms.effective_of(vm)}
        (why,) = ms._version_problems([vm], effective)
        assert "runs QEMU 9.1.0" in why
        vm.machine = "pc-q35-9.1"
        monkeypatch.setattr(ms, "_runs_recorded_machine", lambda vm: True)
        assert ms._version_problems([vm], effective) == []
        vm.nvme_sizes = [GB]
        (why,) = ms._version_problems([vm], effective)
        assert "cannot save local NVMe" in why
        vm.nvme_sizes = []
        monkeypatch.setattr(
            ms, "qemu_build", lambda arch: "QEMU emulator version 8.2.2"
        )
        (why,) = ms._version_problems([vm], effective)
        assert "runs QEMU 9.1.0" in why


def test_a_vm_started_under_another_crash_policy_is_not_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vm = VMInfo(name="co1-a", ip="", pid=7, kdump=True)
    argv = [b"qemu", b"-qmp", b"unix:/s/co1-a.watch.qmp,server=on,wait=off"]
    monkeypatch.setattr(ms, "is_macos", lambda: False)
    monkeypatch.setattr(ms.processes, "argv", lambda _pid: argv)
    builds = {vm.arch: "unknown"}
    effective = {vm.name: ms.effective_of(vm)}
    (why,) = ms._version_problems([vm], effective, builds)
    assert "crash policy changed since QEMU started" in why
    vm.kdump = False
    effective = {vm.name: ms.effective_of(vm)}
    assert ms._version_problems([vm], effective, builds) == []


def test_interrupted_restore_copy_leaves_original_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = tmp_path / "disk.img"
    disk.write_bytes(b"original")

    def interrupt(_src: Path, dst: Path, *, sparse: bool) -> None:
        dst.write_bytes(b"partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(ms, "_copy", interrupt)
    with pytest.raises(KeyboardInterrupt):
        ms._put_back(tmp_path / "saved", disk, sparse=True)
    assert disk.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [disk]


def test_a_qemu_that_does_not_run_has_no_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "qemu"
    binary.write_text("#!/bin/sh\necho QEMU emulator version 9.2.2\nexit 3\n")
    binary.chmod(0o755)
    monkeypatch.setattr(ms, "qemu_binary_for_arch", lambda arch: str(binary))
    assert ms.qemu_build("x86_64") == "unknown (exit status 3)"


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="GNU's or macOS's cp"
)
def test_the_real_copy_keeps_holes(tmp_path: Path) -> None:
    src = tmp_path / "disk.img"
    with open(src, "wb") as f:
        f.truncate(64 * 1024 * 1024)
        f.write(b"superblock")
    dst = tmp_path / "copy.img"
    ms._copy(src, dst, sparse=True)
    assert dst.stat().st_size == src.stat().st_size
    assert dst.stat().st_blocks * 512 < 1024 * 1024
    assert dst.read_bytes()[:10] == b"superblock"
