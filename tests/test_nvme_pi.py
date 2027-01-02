from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from ltvm_pkg import local_sh, mem_snapshot, nvme_pi, qemu_run
from ltvm_pkg.vm_state import VMInfo


@pytest.mark.parametrize(
    ("mode", "intervals"),
    [("512", [512]), ("4096", [4096]), ("mixed", [4096, 512])],
)
def test_ost_qemu_disks(
    tmp_path: Path, mode: str, intervals: list[int]
) -> None:
    vm = VMInfo(
        name="example-long-vm-name",
        ip="192.0.2.1",
        disk_dir=str(tmp_path),
        mdt_disks=1,
        ost_disks=len(intervals),
        nvme_sizes=[1 << 30],
        ost_pi=mode,
    )
    for path in [*vm.disk_paths(), *vm.nvme_paths()]:
        path.touch()

    assert qemu_run.data_disk_args(vm, "virtio-blk-pci")[1::4] == [
        "virtio-blk-pci,drive=disk1,iothread=diskio"
    ]
    args = qemu_run.nvme_disk_args(vm)
    assert args[3].startswith("nvme,drive=nvme0,serial=")
    for n, expected in enumerate(intervals, 1):
        drive_id = f"pi-ost{n}"
        assert f"file={vm.disk_path(n + 1)}," in args[4 + (n - 1) * 6 + 1]
        assert f"nvme,id={drive_id},serial={nvme_pi.serial(vm.name, n)}" in args
        assert (
            f"nvme-ns,bus={drive_id},drive={drive_id},nsid=1,ms=8,mset=0,pi=1,"
            f"logical_block_size={expected},physical_block_size=4096"
        ) in args
    assert "--ost-pi" in mem_snapshot.unsupported(vm)[0] and len(
        {nvme_pi.serial(vm.name, n) for n in range(1, len(intervals) + 1)}
    ) == len(intervals)


def test_guest_osts_follow_controller_serials() -> None:
    vm = VMInfo(
        name="server",
        ip="192.0.2.1",
        mdt_disks=1,
        ost_disks=2,
        ost_pi="mixed",
    )
    script = local_sh.disks_block(vm)
    assert "MDSDEV1=/dev/vdb" in script
    assert "OSTDEV1=/dev/vdc" not in script
    for n, interval in [(1, 4096), (2, 512)]:
        serial = nvme_pi.serial(vm.name, n)
        assert (
            f"OSTDEV{n}=/dev/disk/by-id/nvme-QEMU_NVMe_Ctrl_{serial}_1"
            in script
        )
        assert f"LTVM_PI_INTERVAL[{n}]={interval}" in script
    assert "FLAKEY=false" in script
    assert "FLAKEY" not in local_sh.disks_block(replace(vm, ost_pi=""))


@pytest.mark.parametrize(
    ("source", "fmt", "interval", "checksums", "fails"),
    [
        ("/dev/nvme42n1", "T10-DIF-TYPE1-CRC", "512", "crc32c [t10crc512]", ""),
        (
            "/dev/dm-0",
            "T10-DIF-TYPE1-CRC",
            "512",
            "[t10crc512]",
            "mounted /dev/dm-0",
        ),
        ("/dev/nvme42n1", "none", "512", "[t10crc512]", "has none"),
        (
            "/dev/nvme42n1",
            "T10-DIF-TYPE1-CRC",
            "4096",
            "[t10crc512]",
            "4096 bytes",
        ),
        (
            "/dev/nvme42n1",
            "T10-DIF-TYPE1-CRC",
            "512",
            "[crc32c] t10crc512",
            "active T10",
        ),
        ("/dev/nvme42n1", "T10-DIF-TYPE1-CRC", "512", "", "active T10"),
    ],
)
def test_post_mount_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    fmt: str,
    interval: str,
    checksums: str,
    fails: str,
) -> None:
    sysfs = tmp_path / "nvme42n1" / "integrity"
    sysfs.mkdir(parents=True)
    (sysfs / "format").write_text(fmt)
    (sysfs / "protection_interval_bytes").write_text(interval)
    monkeypatch.setattr(
        nvme_pi,
        "_DEVICE_CHECK",
        nvme_pi._DEVICE_CHECK.replace("/sys/block", "$PI_SYSFS"),
    )
    script = r"""
OSTDEV1=/dev/disk/by-id/test-pi
LTVM_PI_INTERVAL[1]=512
FSNAME=testfs
LCTL=lctl
readlink() {
    case "${@: -1}" in
        /dev/disk/by-id/test-pi) echo /dev/nvme42n1 ;;
        /dev/*) echo "${@: -1}" ;;
    esac
}
findmnt() { echo "$PI_MOUNT"; }
export -f readlink findmnt
facet_index() { echo 0; }
facet_mntpt() { echo /mnt/testfs-ost1; }
do_facet_vp() { shift; "$@"; }
lctl() {
    [[ $3 == 'osc.testfs-OST0000-osc-[^mM]*.checksum_type' ]] || return 1
    echo "$PI_CHECKSUM"
}
""" + nvme_pi.mount_check()
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            "PI_SYSFS": str(tmp_path),
            "PI_MOUNT": source,
            "PI_CHECKSUM": checksums,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == bool(fails), (result.stdout, result.stderr)
    if fails:
        assert fails in result.stderr
    else:
        assert (
            "testfs-OST0000" in result.stdout and "[t10crc512]" in result.stdout
        )
