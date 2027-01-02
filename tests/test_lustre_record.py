"""Which one is the truth: the settings of a VM's last deploy, which its
.info keeps in one LUSTRE line, or its cfg/local.sh.

The line goes with the deploy that wrote it, and an ltvm that does not know
it changes the deploy alone.  A mount goes by the file in every case, and
one that somebody edited is what the record says from then on."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    deploy,
    local_sh,
    lustre_deploy,
    lustre_mount,
    mem_snapshot,
    vm_commands,
    vm_fork,
    vm_state,
)
from ltvm_pkg.vm_state import ClusterInfo, load_nodes
from tests.guest_cfg import GuestCfg
from tests.host_marks import needs_gnu_sed

pytestmark = needs_gnu_sed

FOUR = {"ip_family": "ipv4", "ost_count": 4, "fstype": "ldiskfs"}


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GuestCfg:
    """Each deploy is a second after the one before."""
    box = GuestCfg(tmp_path, monkeypatch)
    clock = iter(range(1000, 2000))
    monkeypatch.setattr(
        lustre_deploy, "time", SimpleNamespace(time=lambda: next(clock))
    )
    return box


def _line(box: GuestCfg) -> str:
    text = box.vm.info_path.read_text()
    return "".join(ln for ln in text.splitlines() if ln.startswith("LUSTRE="))


def _lines_of_the_record(box: GuestCfg, drop: str) -> None:
    path = box.vm.info_path
    kept = [ln for ln in path.read_text().splitlines() if drop not in ln]
    path.write_text("\n".join(kept) + "\n")


def test_a_deploy_records_what_it_set(box: GuestCfg) -> None:
    """In the write that it makes anyway."""
    writes = []
    real = vm_state._atomic_write
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            vm_state,
            "_atomic_write",
            lambda path, text, *a, **kw: (
                writes.append(text),
                real(path, text, *a, **kw),
            ),
        )
        assert box.deploy("--ost-count", "4") == FOUR
    (text,) = [t for t in writes if "LAST_DEPLOY=1000\n" in t]
    assert json.loads(_line(box)[7:]) == {"deploy": 1000, **FOUR}
    assert f"{_line(box)}\n" in text
    # A plain deploy keeps it.
    assert box.deploy() == FOUR
    assert json.loads(_line(box)[7:])["deploy"] == 1001


def _before_the_line(box: GuestCfg) -> None:
    _lines_of_the_record(box, "LUSTRE=")


def _older_deploy(box: GuestCfg) -> None:
    """With --ost-count 4, where the line has 3."""
    vm = box.vm
    vm.lustre["ost_count"] = 3
    vm.save()
    vm._update_fields({"LAST_DEPLOY": 1500})


def _older_set(box: GuestCfg) -> None:
    """It writes every line that it knows."""
    vm = box.vm
    vm.lustre = {}
    vm.save()


def _old_snapshot(box: GuestCfg) -> None:
    _restore_memory(box, {"last_deploy": 900, "build_path": "/b", "kver": "k"})


def _root_disk_restored(box: GuestCfg) -> None:
    box.vm.update_lustre({})


def _broken(box: GuestCfg) -> None:
    path = box.vm.info_path
    path.write_text(path.read_text().replace(_line(box), 'LUSTRE={"deploy":'))


def _not_a_record(box: GuestCfg) -> None:
    path = box.vm.info_path
    path.write_text(path.read_text().replace(_line(box), "LUSTRE=[1]"))


@pytest.mark.parametrize(
    "then",
    [
        _before_the_line,
        _older_deploy,
        _older_set,
        _old_snapshot,
        _root_disk_restored,
        _broken,
        _not_a_record,
    ],
    ids=lambda f: f.__name__[1:],
)
def test_a_line_that_is_not_the_last_deploys_has_no_say(
    box: GuestCfg,
    then: Callable[[GuestCfg], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The guest is asked, as it was before there was a line.  Asking saves
    nothing and says nothing; the next deploy does."""
    box.deploy("--ost-count", "4", "--mdt-fstype", "zfs")
    then(box)
    capsys.readouterr()
    record = box.vm.info_path.read_text()
    assert load_nodes("v").settings() == {}
    found = box.look()
    assert (found.targets, found.zfs) == (5, True)
    assert box.vm.info_path.read_text() == record
    assert "cfg/local.sh" not in capsys.readouterr().err
    assert box.deploy() == {**FOUR, "fstypes": {"mdt": "zfs"}}


def test_a_new_image_has_nothing_of_the_last_deploy(box: GuestCfg) -> None:
    """`vm reimage` records no deploy, and a root disk with none has the
    stock file."""
    box.deploy("--ost-count", "4", "--fstype", "zfs")
    vm = box.vm
    vm.last_deploy = 0
    vm.save()
    assert load_nodes("v").settings() == {}
    box._copy()
    assert not box.look().zfs
    assert box.deploy() == {"ip_family": "ipv4", "fstype": "ldiskfs"}


# === snapshots and templates ===


def _restore_memory(box: GuestCfg, deploy: dict[str, Any]) -> None:
    manifest = {"nodes": {"v": {"deploy": deploy}}}
    mem_snapshot._record_deploy(manifest, [box.vm], None)


def test_a_memory_snapshot_brings_its_settings_back(box: GuestCfg) -> None:
    """The disks hold that deploy again, and so does the record."""
    box.deploy("--ost-count", "4")
    vm = box.vm
    saved = {k: getattr(vm, k) for k in mem_snapshot._DEPLOY}
    assert "lustre" not in mem_snapshot.config_of(vm)
    disk = box.cfg.read_text()
    box.deploy("--ost-count", "6")
    box.cfg.write_text(disk)
    _restore_memory(box, json.loads(json.dumps(saved)))
    assert load_nodes("v").settings() == FOUR


def test_a_root_disk_snapshot_drops_the_line(
    box: GuestCfg,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The last deploy that the record names is not the disk's."""
    from contextlib import nullcontext

    box.deploy("--ost-count", "4")
    monkeypatch.setattr(mem_snapshot, "overlay_tags", lambda vm: ["t"])
    monkeypatch.setattr(vm_commands, "is_running", lambda vm: False)
    monkeypatch.setattr(vm_commands, "_require_manageable", lambda *a: None)
    monkeypatch.setattr(vm_commands, "_require_signalable", lambda *a: None)
    monkeypatch.setattr(vm_commands, "_in_hand", lambda *a: nullcontext())
    monkeypatch.setattr(vm_commands, "_recheck", lambda vm, verb: vm)
    monkeypatch.setattr(vm_commands, "_while_stopped", lambda *a: nullcontext())
    rc = [0]
    monkeypatch.setattr(
        vm_commands,
        "run",
        lambda *a: subprocess.CompletedProcess([], rc[0], "", "no"),
    )
    vm_commands._change_root_disk("v", "snapshot", "-c", "t", "", "")
    assert load_nodes("v").settings() == FOUR
    rc[0] = 1
    with pytest.raises(RuntimeError):
        vm_commands._change_root_disk("v", "restore", "-a", "t", "", "")
    assert load_nodes("v").settings() == FOUR
    rc[0] = 0
    vm_commands._change_root_disk("v", "restore", "-a", "t", "", "")
    assert not box.vm.lustre
    # The disk is restored before the record, so it can only be said.
    for deployed in (False, True):
        with monkeypatch.context() as mp:
            mp.setattr(vm_state, "_atomic_write", _refuse)
            vm_commands._change_root_disk("v", "restore", "-a", "t", "", "")
        said = "warning: v: its root disk is the" in capsys.readouterr().err
        assert said == deployed
        box.deploy("--ost-count", "4")


def _refuse(*a: Any, **kw: Any) -> None:
    raise PermissionError("not yours")


def test_an_older_ltvms_cluster_snapshot_has_no_osts_in_ram(
    box: GuestCfg,
) -> None:
    """Regression: the setting stayed that of a later deploy, and the next
    one took the count for that deploy's too."""
    was = {"ip_family": "ipv4", "ost_count": 6, "fstype": "ldiskfs"}
    c = box.cluster(**was)
    box.deploy_cluster("--ram-osts", "3")
    c = ClusterInfo.load("c")
    assert c.ram
    manifest = {"nodes": {}, "cluster": {"nodes": ["v"], **was}}
    mem_snapshot._record_deploy(manifest, [], c)
    assert ClusterInfo.load("c").settings() == was


def test_an_older_ltvm_reads_a_forks_template(
    box: GuestCfg, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It passes what the template holds to VMInfo and ClusterInfo, which
    take no field that they do not know."""
    box.deploy("--ost-count", "4")
    for name in ("_check_layout", "_save_devices", "_freeze_disks"):
        monkeypatch.setattr(vm_fork, name, lambda *a: None)
    for name in ("_freeze_base", "_measure_pages"):
        monkeypatch.setattr(vm_fork, name, lambda *a: None, raising=False)
    monkeypatch.setattr(vm_fork, "_quiesce", lambda vm: "")
    monkeypatch.setattr(vm_fork.mem_snapshot_qmp, "pause_all", lambda vms: None)
    kept: dict[str, Any] = {}

    def dumps(data: Any, **kw: Any) -> str:
        kept.update(data)
        raise InterruptedError

    monkeypatch.setattr(vm_fork.json, "dumps", dumps)
    cluster = ClusterInfo("c", [{"name": "c-a", "roles": ["mgs"]}], ram=True)
    partial = tmp_path / "p"
    (partial / "v").mkdir(parents=True)
    with pytest.raises(InterruptedError):
        vm_fork.freeze([box.vm], partial, partial, {}, "", 0.0, cluster, {})
    assert not {"lustre", "resumes"} & kept["sources"][0].keys()
    assert kept["cluster"].keys() == {"name", "nodes", "owner_id"}
    monkeypatch.undo()
    (tmp_path / vm_fork.MANIFEST).write_text(
        json.dumps({**kept, "sources": []})
    )
    loaded = vm_fork.Template.load(tmp_path).cluster
    assert loaded and loaded.settings() == cluster.settings()


# === a hand edit ===

EDIT = ("OSTCOUNT:-4}", "OSTCOUNT:-3}")


def test_a_mount_takes_over_what_somebody_edited(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    box.deploy("--ost-count", "4")
    box.edit(*EDIT)
    capsys.readouterr()
    assert box.look().targets == 4
    (said,) = capsys.readouterr().err.splitlines()
    assert said == (
        "v: cfg/local.sh has ost_count 3 where the record has ost_count 4; "
        "using the file's, and recording it"
    )
    assert load_nodes("v").settings() == {**FOUR, "ost_count": 3}
    # It is said once.
    assert box.look().targets == 4
    assert "cfg/local.sh" not in capsys.readouterr().err


def test_a_deploy_does_too(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    """One that moves the MDT to ZFS brings ZFS along."""
    box.deploy("--ost-count", "4", "--fstype", "ldiskfs")
    box.edit(*EDIT)
    box.edit("env_FSTYPE:-ldiskfs}", "env_FSTYPE:-zfs}  # mine")
    box.host.builds.clear()
    capsys.readouterr()
    assert box.deploy() == {**FOUR, "ost_count": 3, "fstype": "zfs"}
    assert capsys.readouterr().err.count("using the file's") == 1
    assert box.source("OSTCOUNT", "FSTYPE") == "3 zfs"
    assert "--zfs" in box.host.builds[0]


def test_an_option_wins_over_both(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    box.deploy("--ost-count", "4")
    box.edit(*EDIT)
    capsys.readouterr()
    assert box.deploy("--ost-count", "5") == {**FOUR, "ost_count": 5}
    assert "using the file's" not in capsys.readouterr().err
    assert box.source("OSTCOUNT") == "5"


def test_an_edit_that_is_no_plain_value_stands(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record cannot hold it, so it says nothing of it."""
    box.deploy("--ost-count", "4", "--fstype", "ldiskfs")
    box.edit("OSTCOUNT=${_ltvm_env_OSTCOUNT:-4}", "OSTCOUNT=$((1 + 2))")
    box.edit("FSTYPE=${_ltvm_env_FSTYPE:-ldiskfs}", "FSTYPE=btrfs")
    capsys.readouterr()
    assert box.look().targets == 4
    assert "using the file's" not in capsys.readouterr().err
    assert load_nodes("v").settings() == FOUR
    assert box.deploy() == {"ip_family": "ipv4"}
    assert box.source("OSTCOUNT", "FSTYPE") == "3 btrfs"


def test_a_record_that_cannot_be_written_stops_nothing(
    box: GuestCfg,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A mount of somebody else's VM, for one."""
    box.deploy("--ost-count", "4")
    box.edit(*EDIT)
    monkeypatch.setattr(vm_state, "_atomic_write", _refuse)
    assert box.look().targets == 4
    assert "warning: not recorded: not yours" in capsys.readouterr().err


# === a deploy that fails ===


@pytest.mark.parametrize(
    "step, fault",
    [
        ("prepare_ost_files", RuntimeError("no room")),
        ("verify_deployed_modules", RuntimeError("wrong modules")),
        ("verify_deployed_modules", KeyboardInterrupt()),
    ],
)
def test_a_deploy_cut_short_leaves_the_settings(
    box: GuestCfg,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
    fault: BaseException,
) -> None:
    """Regression: it left the staging's stock file, and the next deploy
    took the defaults in that for an edit."""
    has = box.deploy("--ost-count", "3", "--fstype", "zfs")

    def fail(*a: Any, **kw: Any) -> None:
        # The stock file is there by now.
        assert box.source("OSTCOUNT", "FSTYPE") == "2 ldiskfs"
        raise fault

    with monkeypatch.context() as mp:
        mp.setattr(deploy, step, fail)
        with pytest.raises(type(fault)):
            box.send(ost_count=100)
    assert box.source("OSTCOUNT", "FSTYPE") == "3 zfs"
    assert load_nodes("v").settings() == has
    capsys.readouterr()
    assert box.deploy() == has
    assert "using the file's" not in capsys.readouterr().err


def _down(c: ClusterInfo, names: list[str]) -> None:
    raise RuntimeError(f"not running: {names[0]}")


def test_a_deploy_does_not_guess_the_settings(
    box: GuestCfg,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression: with the guest away for a moment, a VM on ZFS whose MDT
    was to go to ldiskfs went there whole."""
    box.deploy("--fstype", "zfs")
    _before_the_line(box)
    box.host.builds.clear()

    def lost(*a: Any) -> str:
        raise RuntimeError("connection lost")

    with monkeypatch.context() as mp:
        mp.setattr(lustre_deploy, "read_local_sh", lost)
        assert box.ltvm_deploy("--mdt-fstype", "ldiskfs") != 0
        assert "connection lost" in capsys.readouterr().err
        # One that is down is called that.
        mp.setattr(lustre_mount, "require_up", _down)
        assert box.ltvm_deploy("--mdt-fstype", "ldiskfs") != 0
        assert "not running: v" in capsys.readouterr().err
    assert not box.host.builds
    now = box.deploy("--mdt-fstype", "ldiskfs")
    assert (now["fstype"], now["fstypes"]) == ("zfs", {"mdt": "ldiskfs"})


# === a cluster ===


@pytest.mark.parametrize("mounts", [False, True])
def test_an_older_deploy_puts_a_clusters_osts_in_files(
    box: GuestCfg, mounts: bool
) -> None:
    """It writes no record if the count is the same, so the record still
    has them in RAM.  Regression: the next deploy went back to the disks,
    and removed the files."""
    box.cluster()
    assert box.deploy_cluster("--ram-osts", "4")["ram"]
    assert box.source("OSTCOUNT", "OSTDEV3") == "4 /dev/ram2"
    record = ClusterInfo.load("c").path.read_text()
    box.deploy_cluster("--ost-count", "4")
    ClusterInfo.load("c").path.write_text(record)
    (box.files / "ost3").write_text("x")
    if mounts:
        assert box.look("c").targets == 5
        assert "ram" not in ClusterInfo.load("c").settings()
    now = box.deploy_cluster()
    assert now == {"ip_family": "ipv4", "ost_count": 4, "fstype": "ldiskfs"}
    assert box.source("OSTCOUNT", "OSTDEV3") == f"4 {box.files}/ost3"
    assert (box.files / "ost3").exists()
    # Those that are in RAM are for one deploy.
    box.deploy_cluster("--ram-osts", "4")
    assert "ost_count" not in box.deploy_cluster()
    assert box.source("OSTCOUNT") == "2"


def test_a_cluster_deploy_records_what_it_learned(box: GuestCfg) -> None:
    """An older ltvm left no backend on record."""
    c = box.cluster(ip_family="ipv4")
    box._copy()
    with box.cfg.open("a") as f:
        f.write(local_sh.generate_local_sh(c, fstype="zfs"))
    assert box.deploy_cluster() == {"ip_family": "ipv4", "fstype": "zfs"}


def test_a_clusters_backends_are_its_nodes(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression: a VM's OSTFSTYPE stayed in effect under the cluster's
    FSTYPE."""
    box.deploy("--ost-fstype", "zfs")
    box.cluster()
    box.deploy_cluster("--fstype", "ldiskfs")
    assert box.source("FSTYPE", "OSTFSTYPE") == "ldiskfs"
    assert not box.look("c").zfs
    for option in ("--ost-fstype=zfs", "--ip-family=ipv6"):
        box.host.builds.clear()
        capsys.readouterr()
        assert box.ltvm_deploy(option) != 0
        said = option.replace("=", " ")
        assert f"ltvm cluster deploy c {said}`" in capsys.readouterr().err
        assert not box.host.builds
    assert box.ltvm_deploy("--zfs") == 0
    assert box.source("FSTYPE", "OSTFSTYPE") == "ldiskfs"


def test_an_edit_of_a_clusters_file(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same, for what its record can take over.  A count that is not
    on record still refuses the mount: a deploy stopped halfway leaves
    one."""
    roles = ["mgs", "mds", "oss", "client"]
    node = {"name": "v", "roles": roles, "mdt_disks": 1, "ost_disks": 2}
    c = ClusterInfo("c", [node], ip_family="ipv4", fstype="ldiskfs")
    c.save()
    box._copy()
    with box.cfg.open("a") as f:
        f.write(local_sh.generate_local_sh(c))
    lustre_mount._look(c, c.local_node(), "rhel")
    assert "using the file's" not in capsys.readouterr().err
    box.edit("env_FSTYPE:-ldiskfs}", "env_FSTYPE:-zfs}")
    assert lustre_mount._look(c, c.local_node(), "rhel").zfs
    assert "c: cfg/local.sh has fstype zfs" in capsys.readouterr().err
    assert ClusterInfo.load("c").fstype == c.fstype == "zfs"
    box.edit("OSTCOUNT:-2}", "OSTCOUNT:-3}")
    with pytest.raises(SystemExit):
        lustre_mount._look(c, c.local_node(), "rhel")


def test_a_cluster_of_an_older_ltvm_is_not_taken_for_edited(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    """It had no address family on record unless one was asked for."""
    c = ClusterInfo("c", [{"name": "v", "roles": ["mgs"]}], fstype="zfs")
    local_sh.take_over(c, local_sh.generate_local_sh(c, fstype="zfs"))
    assert not capsys.readouterr().err
    assert not c.path.exists()
