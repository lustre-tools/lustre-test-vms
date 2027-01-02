"""cfg/local.sh: what ltvm's blocks say, for a VM and for a cluster, and
what a deploy and a mount leave of the file."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import deploy, local_sh
from ltvm_pkg.local_sh import BACKENDS, BLOCKS, DISKS, LNET, OST_COUNT, RAM_OSTS
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_net import SshFailed
from ltvm_pkg.vm_state import ClusterInfo, VMInfo, one_node
from tests.guest_cfg import ETH0, STOCK, GuestCfg
from tests.host_marks import needs_gnu_sed

pytestmark = needs_gnu_sed


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GuestCfg:
    return GuestCfg(tmp_path, monkeypatch)


def _vm(mdt: int = 1, ost: int = 2, size: int = 0, **kw: Any) -> VMInfo:
    return VMInfo(
        "v", "10.0.0.1", mdt_disks=mdt, ost_disks=ost, disk_size=size, **kw
    )


# === a VM's disks ===


def test_mdts_start_at_vdb_and_osts_come_after_them() -> None:
    lines = local_sh.disks_block(_vm(2, 3)).splitlines()
    assert "MDSCOUNT=${_ltvm_env_MDSCOUNT:-2}" in lines
    assert "OSTCOUNT=${_ltvm_env_OSTCOUNT:-3}" in lines
    assert [ln for ln in lines if "DEV" in ln] == [
        "MDSDEV1=/dev/vdb",
        "MDSDEV2=/dev/vdc",
        "OSTDEV1=/dev/vdd",
        "OSTDEV2=/dev/vde",
        "OSTDEV3=/dev/vdf",
    ]


def test_targets_of_one_kind_alone() -> None:
    text = local_sh.disks_block(_vm(1, 0, 1 << 20))
    assert "MDSDEV1=/dev/vdb\n" in text and "MDSSIZE=1024\n" in text
    assert "OSTCOUNT" not in text and "OSTSIZE" not in text
    text = local_sh.disks_block(_vm(0, 2))
    assert "OSTDEV1=/dev/vdb\n" in text and "OSTDEV2=/dev/vdc\n" in text
    assert "MDSCOUNT" not in text


def test_sizes_are_in_kb_or_left_out() -> None:
    text = local_sh.disks_block(_vm(size=500 << 20))
    assert "MDSSIZE=512000\n" in text and "OSTSIZE=512000\n" in text
    assert "SIZE" not in local_sh.disks_block(_vm())


def test_stop_keeps_dm_flakey_mappers() -> None:
    """CLEANUP_DM_DEV stays the framework's false, as in CI: with true,
    every stop() drops the mapper while ${facet}_dev can still name it, and
    the next start fails (sanity 160h, 278)."""
    assert "CLEANUP_DM_DEV" not in local_sh.disks_block(_vm())


def test_client_defaults_for_setup() -> None:
    """init_gss() runs before init_clients_lists() and needs both."""
    text = local_sh.disks_block(_vm())
    assert "CLIENTS=${CLIENTS:-$HOSTNAME}\n" in text
    assert "CLIENTCOUNT=${CLIENTCOUNT:-1}\n" in text


def test_a_vm_names_no_host() -> None:
    """A fork of it has another name."""
    c = one_node(_vm())
    files = local_sh.OstPlan({3: "v"}, 1024)
    ram = local_sh.OstPlan({1: "v"}, 1024, ram=True, ram_mdts=1)
    texts = [
        local_sh.disks_block(_vm()),
        local_sh.osts_block(_vm(), 3, files),
        local_sh.osts_block(_vm(), 1, ram),
    ]
    assert "_HOST" not in "".join(texts)
    assert c.single


# === writing it ===


def test_a_block_is_written_again_where_it_is(box: GuestCfg) -> None:
    """Regression: a mount deleted its block and appended it again, past the
    RAM OSTs' one, which put the OSTs back on the virtio disks."""
    old = local_sh.block(DISKS, ["OSTCOUNT=1", "OSTDEV1=/dev/vdz"])
    later = local_sh.block(RAM_OSTS, ["OSTCOUNT=2", "OSTDEV1=/dev/ram0"])
    box.cfg.write_text(f"{STOCK}{old}\n{later}TSTUSR=me\n")
    for _ in range(2):
        deploy.configure_vm(box.vm, "rhel")
    body = box.cfg.read_text()
    assert body.index(DISKS) < body.index(RAM_OSTS)
    assert body.count(DISKS) == body.count(BLOCKS[DISKS]) == 1
    assert "OSTDEV1=/dev/vdc" in body and "/dev/vdz" not in body
    assert box.source("OSTDEV1", "TSTUSR") == "/dev/ram0 me"


@pytest.mark.parametrize(
    "family, lib", [("rhel", "/usr/lib64/"), ("debian", "/usr/lib/")]
)
def test_each_os_has_its_libdir(family: str, lib: str) -> None:
    script = local_sh.write_script(family, {OST_COUNT: "", DISKS: "x\n"})
    assert f"{lib}lustre/tests/cfg/local.sh" in script
    assert script.count("/usr/lib") == script.count(lib)


@pytest.mark.parametrize(
    "rc, error, said",
    [
        (1, RuntimeError, "local.sh: no such dir"),
        (125, RuntimeError, "^no such dir$"),
        (255, SshFailed, "no such dir"),
    ],
)
def test_a_write_that_fails_says_so(
    rc: int, error: type[Exception], said: str
) -> None:
    r = subprocess.CompletedProcess([], rc, "", "no such dir")
    with patch.object(deploy, "run_ssh", return_value=r):
        with pytest.raises(error, match=said):
            deploy.write_local_sh("10.0.0.1", "rhel", {DISKS: "x"})


def test_a_write_in_the_guest_that_fails_is_seen(box: GuestCfg) -> None:
    """Whichever of its steps it is."""
    box.cfg.parent.rename(box.root / "gone")
    for blocks in ({DISKS: "x"}, {DISKS: ""}, {DISKS: "x", LNET: ""}):
        with pytest.raises(RuntimeError, match="cannot write .*local.sh"):
            deploy.write_local_sh("10.0.0.1", "rhel", blocks)


def test_a_mount_stops_if_it_cannot_write_the_disks(box: GuestCfg) -> None:
    """It would set up the targets of the stock file."""
    box.cfg.write_text(STOCK)
    later = deploy.layout_script(box.vm, "rhel")
    (box.cfg.parent / "local.sh.ltvmnew").mkdir()
    with pytest.raises(RuntimeError, match="cannot write .*local.sh"):
        deploy.configure_vm(box.vm, "rhel")
    with pytest.raises(RuntimeError, match="cannot write .*local.sh"):
        box.look()
    # As a suite run under timewarp has it.
    r = box._run(f"( set -e\n{later}\necho went on )")
    assert r.returncode and not r.stdout


def test_without_lustre_there_is_no_file(box: GuestCfg) -> None:
    box.cfg.parent.rename(box.root / "gone")
    with pytest.raises(RuntimeError, match="is Lustre installed there?"):
        box.look()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_a_file_that_cannot_be_read_is_not_an_empty_one(box: GuestCfg) -> None:
    text = STOCK + local_sh.fstype_block("zfs")
    box.cfg.write_text(text)
    box.cfg.chmod(0)
    with pytest.raises(RuntimeError, match="cannot read .*local.sh"):
        deploy.read_local_sh("10.0.0.1")
    with pytest.raises(RuntimeError, match="cannot write .*local.sh"):
        deploy.write_local_sh("10.0.0.1", "rhel", {DISKS: "x"})
    box.cfg.chmod(0o600)
    assert box.cfg.read_text() == text
    box.cfg.unlink()
    assert deploy.read_local_sh("10.0.0.1") == ""


def test_an_older_environment_block_is_replaced(box: GuestCfg) -> None:
    box.cfg.write_text(
        f"{local_sh.ENV_SAVE_BEGIN} ---\n"
        "_ltvm_env_MDSCOUNT=${MDSCOUNT-}\n"
        "_ltvm_env_OSTCOUNT=${OSTCOUNT-}\n"
        f"{local_sh.ENV_SAVE_END} ---\n{STOCK}"
    )
    blocks = {BACKENDS: local_sh.fstype_block("zfs")}
    deploy.write_local_sh("10.0.0.1", "rhel", blocks)
    body = box.cfg.read_text()
    assert body.startswith(local_sh.ENV_SAVE_BEGIN)
    assert body.count(local_sh.ENV_SAVE_BEGIN) == 1
    assert box.source("FSTYPE", FSTYPE="ldiskfs") == "ldiskfs"


# === OSTs in RAM ===


def _ram(box: GuestCfg, **own: Any) -> tuple[str, str]:
    """The shell that loads brd, and the block."""
    box.send(**own)
    (brd,) = [s for s in box.sent if "modprobe brd" in s]
    return brd, local_sh.parse(box.cfg.read_text())[RAM_OSTS]


def test_osts_in_ram_win_over_the_disks(box: GuestCfg) -> None:
    """Both blocks stay in the file, which matters when working out why an
    OST is not where it was expected."""
    brd, block = _ram(box, ram_osts=4)
    for n in range(4):
        assert f"OSTDEV{n + 1}=/dev/ram{n}\n" in block
    assert "OSTDEV1=/dev/vdc\n" in box.cfg.read_text()
    assert box.source("OSTCOUNT", "OSTDEV1") == "4 /dev/ram0"
    # Without --ram-mdt the MDT keeps what it had.
    assert "MDS" not in block
    assert box.source("MDSCOUNT", "MDSDEV1") == "1 /dev/vdb"
    assert "want_nr=4" in brd


def test_an_mdt_in_ram_is_after_the_osts(box: GuestCfg) -> None:
    brd, block = _ram(box, ram_osts=4, ram_ost_size_gb=16, ram_mdt=True)
    assert "want_nr=5" in brd and "rd_nr=$want_nr" in brd
    assert "MDSDEV1=/dev/ram4\n" in block
    # brd's rd_size is in KiB, and so are the framework's sizes.
    assert "want_kb=16777216" in brd
    assert "OSTSIZE=16777216\n" in block and "MDSSIZE=16777216\n" in block


def test_brd_is_loaded_again_only_for_another_geometry(box: GuestCfg) -> None:
    """It would fail on a mounted filesystem for no reason.  A device that
    is reloaded may hold an old ldiskfs superblock, which mkfs.lustre
    refuses."""
    brd, _ = _ram(box, ram_osts=2)
    assert '"$have_nr" -lt "$want_nr"' in brd
    assert '"$have_kb" -ne "$want_kb"' in brd
    assert "unmount Lustre first" in brd
    assert "wipefs -a /dev/ram$i" in brd


def test_brd_in_use_stops_the_deploy(box: GuestCfg) -> None:
    r = subprocess.CompletedProcess([], 1, "", "brd is in use; unmount Lustre")
    with patch.object(deploy, "run_ssh", return_value=r):
        with pytest.raises(RuntimeError, match="brd is in use"):
            deploy.plan_ram(one_node(box.vm), {"v": "10.0.0.1"}, 4, 32, 0)


def test_the_next_deploy_goes_back_to_the_disks(box: GuestCfg) -> None:
    box.send(ost_count=4)
    _ram(box, ram_osts=3)
    # The count that they replaced does not come back either.
    box.send()
    assert box.source("OSTCOUNT", "OSTDEV1") == "2 /dev/vdc"
    box.send(ram_osts=3)
    assert box.source("OSTCOUNT") == "3"
    box.send(ost_count=5)
    assert "RAM OST" not in box.cfg.read_text()
    assert box.source("OSTCOUNT", "OSTDEV1") == "5 /dev/vdc"


# === the OST count ===


def test_osts_past_the_disks_are_files(box: GuestCfg) -> None:
    box.send(ost_count=8)
    files = [f"{box.files}/ost{n}" for n in range(3, 9)]
    devices = [f"OSTDEV{n}" for n in range(1, 9)]
    assert box.source(*devices) == " ".join(["/dev/vdc", "/dev/vdd", *files])
    assert box.source("OSTCOUNT", "OSTSIZE") == "8 512000"
    assert box.files.is_dir()
    # The disks' block keeps the first two.
    block = local_sh.parse(box.cfg.read_text())[OST_COUNT]
    assert "OSTDEV1=" not in block and "OSTDEV2=" not in block
    assert box.source("OSTCOUNT", OSTCOUNT="3") == "3"


@pytest.mark.parametrize("each, size", [(400, 400 * 1024), (10, None)])
def test_the_files_share_the_root_disk(
    box: GuestCfg, monkeypatch: pytest.MonkeyPatch, each: int, size: int | None
) -> None:
    """All OSTs are then as large as they, or it is refused."""
    monkeypatch.setattr(deploy, "OST_FILE_MIN_KB", 256 * 1024)
    monkeypatch.setattr(
        deploy, "prepare_ost_files", lambda *a, **kw: 6 * each * 1024
    )
    if size:
        box.send(ost_count=8)
        assert box.source("OSTSIZE") == str(size)
        return
    with pytest.raises(RuntimeError, match="--root-size"):
        box.send(ost_count=8)


def test_fewer_osts_than_disks(box: GuestCfg) -> None:
    box.send(ost_count=1)
    block = local_sh.parse(box.cfg.read_text())[OST_COUNT]
    assert block.splitlines()[1:-1] == ["OSTCOUNT=${_ltvm_env_OSTCOUNT:-1}"]
    assert box.source("OSTCOUNT", "OSTSIZE") == "1 512000"


def test_the_count_survives_a_mount(box: GuestCfg) -> None:
    """A mount and a suite's start write the disks' block again."""
    box.send(ost_count=8)
    deploy.configure_vm(box.vm, "rhel")
    assert box.source("OSTCOUNT") == "8"
    assert box.cfg.read_text().count(OST_COUNT) == 1


def test_a_new_count_removes_the_files_it_drops(box: GuestCfg) -> None:
    box.send(ost_count=8)
    for n in (3, 8):
        (box.files / f"ost{n}").write_text("x")
    box.send(ost_count=4)
    assert box.source("OSTCOUNT", "OSTDEV8") == "4"
    assert box.cfg.read_text().count(OST_COUNT) == 1
    assert [p.name for p in box.files.iterdir()] == ["ost3"]
    # 0 is for the disks again, where nothing keeps what was there.
    box.send(ost_count=0)
    assert box.source("OSTCOUNT") == "2"
    assert OST_COUNT not in box.cfg.read_text()
    assert not list(box.files.iterdir())


def test_userspace_only_removes_no_files(box: GuestCfg) -> None:
    """Lustre may still be running on them."""
    box.send(ost_count=8)
    (box.files / "ost8").write_text("x")
    box.send(ost_count=4, userspace_only=True)
    assert (box.files / "ost8").exists()


def test_space_counts_files_about_to_be_reformatted(box: GuestCfg) -> None:
    """mkfs.lustre recreates a file-backed target empty, so what a kept
    file holds now is space it may use again."""
    box.files.mkdir()
    for name in ("ost3", "ost9"):
        (box.files / name).write_bytes(b"x" * (64 * 1024))
    said = []
    real = box._run

    def run(script: str) -> subprocess.CompletedProcess[str]:
        said.append(real(script))
        return said[-1]

    with patch.object(box, "_run", run):
        free = deploy.prepare_ost_files("10.0.0.1", [3], prune=True)
    avail, used = (int(x) for x in said[-1].stdout.split())
    assert used >= 64
    assert free == avail + used
    assert [p.name for p in box.files.iterdir()] == ["ost3"]


# === the backends ===


def test_each_kind_of_target_can_have_its_own(box: GuestCfg) -> None:
    box.send(fstype="ldiskfs", fstypes={"mdt": "zfs"})
    names = ("FSTYPE", "MDSFSTYPE", "OSTFSTYPE")
    assert box.source(*names) == "ldiskfs zfs"
    # Regression: `FSTYPE=ldiskfs conf-sanity.sh` formatted ZFS.
    assert box.source(*names, FSTYPE="wbcfs") == "wbcfs wbcfs"
    assert box.source(*names, MDSFSTYPE="ldiskfs") == "ldiskfs ldiskfs"
    box.send(fstype="zfs")
    assert box.source(*names) == "zfs"
    assert box.cfg.read_text().count(BACKENDS) == 1


@pytest.mark.parametrize(
    "given", [("btrfs", {}), ("zfs", {"ost": "btrfs"})], ids=str
)
def test_an_unknown_backend_is_refused(given: tuple[str, Any]) -> None:
    with pytest.raises(ValueError, match="unsupported fstype: 'btrfs'"):
        local_sh.fstype_block(*given)
    with pytest.raises(ValueError, match="unsupported fstype: 'btrfs'"):
        local_sh.generate_local_sh(
            ClusterInfo("c", [{"name": "c-m", "roles": ["mgs"]}]),
            fstype=given[0],
            fstypes=given[1],
        )


# === what a deploy keeps: the staging's stock file replaces the VM's ===


def test_a_plain_redeploy_keeps_count_and_fstype(box: GuestCfg) -> None:
    """Regression: --userspace-only after --ost-count 8 --zfs left OSTCOUNT
    4 and FSTYPE ldiskfs on a mounted 8-OST ZFS filesystem."""
    box.send(ost_count=8, fstype="zfs")
    for how in ({"userspace_only": True}, {}):
        now = box.send(**how)
        assert box.source("OSTCOUNT", "FSTYPE") == "8 zfs"
        assert box.source("OSTDEV8") == str(box.files / "ost8")
        body = box.cfg.read_text()
        assert body.count(OST_COUNT) == body.count(BACKENDS) == 1
        assert (now["ost_count"], now["fstype"]) == (8, "zfs")
    box.send(fstype="ldiskfs")
    assert box.source("OSTCOUNT", "FSTYPE") == "8 ldiskfs"


def test_it_is_read_before_the_copy(
    box: GuestCfg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taken as no blocks, a failed read would let a deploy go on and drop
    them."""
    r = subprocess.CompletedProcess([], 255, "", "No route to host")
    monkeypatch.setattr(deploy, "unload_lustre", lambda vm: None)
    monkeypatch.setattr(deploy, "run_ssh", lambda *a, **kw: r)
    copied = []
    monkeypatch.setattr(deploy, "_stream_tree", lambda *a: copied.append(a))
    with pytest.raises(RuntimeError, match="No route to host"):
        box.send()
    assert not copied


def test_an_older_pinned_fstype_comes_back_overridable(box: GuestCfg) -> None:
    box.cfg.write_text(STOCK + local_sh.block(BACKENDS, ["FSTYPE=zfs"]))
    assert box.send()["fstype"] == "zfs"
    assert box.source("FSTYPE") == "zfs"
    assert box.source("FSTYPE", FSTYPE="ldiskfs") == "ldiskfs"


def test_a_nodes_cluster_block_is_kept(box: GuestCfg) -> None:
    """Regression: a single-node deploy to a cluster member dropped its
    cluster block, and cluster llmount then formatted a single-node
    filesystem on the first client.  Its settings are the cluster's."""
    lines = ["mds_HOST=co1-mds", "PDSH='pdsh -S -Rssh -w'", "FSTYPE=zfs"]
    block = local_sh.block(local_sh.CLUSTER, lines)
    box.cfg.write_text(STOCK + block)
    assert box.send(ost_count=3) == {}
    assert box.source("mds_HOST", "PDSH") == "co1-mds pdsh -S -Rssh -w"
    assert box.cfg.read_text().endswith(block)


def test_a_vm_with_nothing_to_set_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = GuestCfg(tmp_path, monkeypatch, mdt_disks=0, ost_disks=0)
    assert box.send() == {}
    assert box.cfg.read_text() == STOCK


# === the net ===


@pytest.fixture
def rdma(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GuestCfg:
    """A VM whose LNet is not tcp on eth0."""
    box = GuestCfg(tmp_path, monkeypatch, shmrdma="auto")
    box.net = f"o2ib0(eth0)\n--\n{ETH0}"
    return box


@pytest.mark.parametrize(
    ("env", "net"),
    [
        ({}, "o2ib 10.0.0.9@o2ib"),
        ({"NETTYPE": "o2ib"}, "o2ib 10.0.0.9@o2ib"),
        ({"NETTYPE": "tcp"}, "tcp vm@tcp"),
        ({"MGSNID": "10.9.9.9@tcp5"}, "tcp 10.9.9.9@tcp5"),
        (
            {"NETTYPE": "o2ib3", "MGSNID": "10.9.9.9@o2ib3"},
            "o2ib3 10.9.9.9@o2ib3",
        ),
    ],
)
def test_the_net_is_lnet_confs_unless_the_environment_names_one(
    rdma: GuestCfg, env: dict[str, str], net: str
) -> None:
    """Regression: `suite run --env NETTYPE=` was put back to the VM's own
    net."""
    rdma.send(lnet=True)
    assert rdma.source("NETTYPE", "MGSNID", **env) == net


def test_a_mount_writes_the_net_if_it_changed(rdma: GuestCfg) -> None:
    rdma.cfg.write_text(STOCK)
    for net, writes in (("10.0.0.9", 2), ("10.0.0.9", 1), ("10.0.0.8", 2)):
        rdma.net = rdma.net.replace("10.0.0.9/", f"{net}/")
        rdma.sent.clear()
        deploy.configure_vm(rdma.vm, "rhel")
        assert len(rdma.sent) == writes
        assert rdma.source("MGSNID") == f"{net}@o2ib"
    assert rdma.cfg.read_text().count(LNET) == 1


def test_a_later_script_writes_the_same(rdma: GuestCfg) -> None:
    """A suite run under timewarp does it in the guest, once that is its."""
    rdma.cfg.write_text(STOCK)
    script = deploy.layout_script(rdma.vm, "rhel")
    assert rdma.cfg.read_text() == STOCK
    assert rdma._run(script).returncode == 0
    once = rdma.cfg.read_text()
    rdma.cfg.write_text(STOCK)
    deploy.configure_vm(rdma.vm, "rhel")
    assert rdma.cfg.read_text() == once


def test_a_nodes_net_is_its_clusters(rdma: GuestCfg) -> None:
    """Its lnet.conf is not even parsed: one that cannot be read must not
    fail its deploy."""
    rdma.net = "nonsense("
    text = STOCK + local_sh.block(local_sh.CLUSTER, ["NETTYPE=tcp"])
    rdma.cfg.write_text(text)
    rdma.send(lnet=True, lnet_required=True)
    deploy.configure_vm(rdma.vm, "rhel")
    assert LNET not in rdma.cfg.read_text()


def test_a_passthrough_hca_takes_its_netdevs_address(rdma: GuestCfg) -> None:
    """The passthrough resolver names the HCA; its address is on the netdev
    that sysfs lists under the HCA's PCI device."""
    rdma.net = (
        f"o2ib0(mlx5_0)\n--\n{ETH0}"
        "3: eth1    inet 10.0.0.7/24 scope global eth1\n"
        "-- ibdev\n/sys/class/infiniband/mlx5_0/device/net/eth1\n"
    )
    rdma.send(lnet=True)
    assert rdma.source("MGSNID") == "10.0.0.7@o2ib"


def test_a_net_that_is_not_there(
    rdma: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    rdma.net = "o2ib0(eth1)\n--\n"
    with pytest.raises(RuntimeError, match="no IPv4 address on eth1"):
        rdma.send(lnet=True, lnet_required=True)
    # A deploy that does not mount leaves the stock lines, and says so.
    rdma.send(lnet=True)
    assert "as shipped" in capsys.readouterr().err
    assert rdma.source("NETTYPE") == "tcp"


def test_only_vms_with_their_own_lnet_are_asked(box: GuestCfg) -> None:
    box.send(lnet=True)
    deploy.configure_vm(box.vm, "rhel")
    assert not any("lnet.conf" in script for script in box.sent)
    assert deploy.uses_own_lnet(_vm(shmrdma="auto"))
    assert deploy.uses_own_lnet(_vm(nics=[NicSpec("tcp")]))


def test_ipv6_nids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    box = GuestCfg(tmp_path, monkeypatch, nics=[NicSpec("tcp")])
    box.net = (
        "tcp0(eth1)\n--\n3: eth1    inet 10.1.0.9/24 scope global eth1\n"
        "3: eth1    inet6 fd00::9/64 scope global\n"
    )
    names = ("MGSNID", "FORCE_LARGE_NID")
    assert box.deploy()["ip_family"] == "ipv4"
    assert box.source(*names) == "10.1.0.9@tcp false"
    assert box.deploy("--ip-family", "ipv6")["ip_family"] == "ipv6"
    assert box.source(*names) == "fd00::9@tcp true"
    # The stock lines hold for another net that the environment names.
    assert box.source(*names, NETTYPE="o2ib") == "vm@o2ib false"
    # A plain deploy and a mount keep it, and ipv4 goes back.
    assert box.deploy()["ip_family"] == "ipv6"
    box.look()
    assert box.source(*names) == "fd00::9@tcp true"
    box.deploy("--ip-family", "ipv4")
    assert box.source(*names) == "10.1.0.9@tcp false"


def test_ipv6_is_not_given_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A guest that does not say its addresses once Lustre is there fails
    the deploy, as the stock file is for IPv4."""
    box = GuestCfg(tmp_path, monkeypatch, nics=[NicSpec("tcp")])
    box.net = (
        "tcp0(eth1)\n--\n3: eth1    inet 10.1.0.9/24 scope global eth1\n"
        "3: eth1    inet6 fd00::9/64 scope global\n"
    )

    def lost(ip: str, script: str, **kw: Any) -> Any:
        if script == local_sh.LNET_PROBE:
            return subprocess.CompletedProcess([], 255, "", "lost")
        return box.run_ssh(ip, script, **kw)

    with patch.object(deploy, "run_ssh", lost):
        assert box.ltvm_deploy("--ip-family", "ipv6") != 0
        assert "lost" in capsys.readouterr().err
        # On IPv4 the stock lines may do.
        assert box.deploy()["ip_family"] == "ipv4"
    assert box.deploy("--ip-family", "ipv6")["ip_family"] == "ipv6"
    with patch.object(deploy, "run_ssh", lost):
        assert box.ltvm_deploy() != 0
    assert box.deploy()["ip_family"] == "ipv6"


def test_ipv6_needs_a_nic_that_has_it(
    box: GuestCfg, capsys: pytest.CaptureFixture[str]
) -> None:
    """Which is said before anything is built."""
    assert box.ltvm_deploy("--ip-family", "ipv6") == 1
    assert "v: no global IPv6 address on eth0" in capsys.readouterr().err
    assert not box.host.builds


# === a cluster of one node, which runs the tests too ===


def _cluster(nodes: int) -> ClusterInfo:
    first = {"name": "c-a", "roles": ["mgs", "mds", "oss", "client"]}
    rest = [{"name": f"c-{i}", "roles": ["client"]} for i in range(1, nodes)]
    return ClusterInfo("c", [{**first, "mdt_disks": 1, "ost_disks": 2}, *rest])


def test_a_node_that_runs_the_tests_has_no_power_control() -> None:
    """FAILURE_MODE=HARD would cut the node that the test runs on."""
    alone = local_sh.generate_local_sh(_cluster(1))
    assert "POWER" not in alone and "PDSH" not in alone
    two = local_sh.generate_local_sh(_cluster(2))
    assert f'POWER_DOWN="{local_sh.POWER_HELPER} off"\n' in two
    assert f'POWER_UP="{local_sh.POWER_HELPER} on"\n' in two
    assert 'PDSH="pdsh -S -Rssh -w"\n' in two


def test_a_clusters_targets_in_ram() -> None:
    """Every OSS numbers the devices alike, and the MDTs are after the
    OSTs, so that no node has one for two targets."""
    c = ClusterInfo(
        "c",
        [
            {"name": "c-m", "roles": ["mgs", "mds"], "mdt_disks": 2},
            {"name": "c-o1", "roles": ["oss"], "ost_disks": 2},
            {"name": "c-o2", "roles": ["oss"], "ost_disks": 1},
        ],
    )
    hosts = {n.name: n.name for n in c.get_nodes()}
    asked = []

    def ssh(ip: str, script: str, **kw: Any) -> Any:
        asked.append((ip, "want_nr=5" in script))
        return subprocess.CompletedProcess([], 0, "", "")

    with patch.object(deploy, "run_ssh", ssh):
        plan = deploy.plan_ram(c, hosts, 3, 1, 2)
    assert asked == [("c-m", True), ("c-o1", True), ("c-o2", True)]
    sizes = {name: 4 << 30 for name in hosts}
    text = local_sh.generate_local_sh(
        c, ost_count=3, plan=plan, disk_sizes=sizes
    )
    lines = [ln for ln in text.splitlines() if "DEV" in ln or "_HOST" in ln]
    assert lines == [
        "mgs_HOST=c-m",
        "mds_HOST=c-m",
        "MDSDEV1=/dev/ram3",
        "mds1_HOST=c-m",
        "MDSDEV2=/dev/ram4",
        "mds2_HOST=c-m",
        "ost_HOST=c-o1",
        "OSTDEV1=/dev/ram0",
        "ost1_HOST=c-o1",
        "OSTDEV2=/dev/ram1",
        "ost2_HOST=c-o2",
        "OSTDEV3=/dev/ram2",
        "ost3_HOST=c-o1",
    ]
    assert "OSTSIZE=1048576\n" in text and "MDSSIZE=1048576\n" in text
