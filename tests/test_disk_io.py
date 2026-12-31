"""The iothread and file options of a VM's disks."""

from __future__ import annotations

from pathlib import Path

import pytest

from ltvm_pkg import disk_io, vm_state
from ltvm_pkg.vm_state import VMInfo

LTVMS = b"x" * 9000 + b"inline-max\0libaio.so.1t64\0"


def _qcow2(path: Path, backing: Path) -> Path:
    name = str(backing).encode()
    path.write_bytes(
        b"QFI\xfb"
        + (3).to_bytes(4, "big")
        + (104).to_bytes(8, "big")
        + len(name).to_bytes(4, "big")
        + bytes(84)
        + name
    )
    return path


@pytest.fixture
def qemu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binary = tmp_path / "qemu-system-x86_64"
    binary.write_bytes(LTVMS)
    monkeypatch.setattr(disk_io, "qemu_mentions", vm_state.qemu_mentions)
    monkeypatch.setattr(
        disk_io, "qemu_binary_for_arch", lambda arch: str(binary)
    )
    return binary


@pytest.fixture
def vm() -> VMInfo:
    return VMInfo(name="d-a", ip="")


def test_every_file_of_a_forks_disk(
    qemu: Path, vm: VMInfo, tmp_path: Path
) -> None:
    base = tmp_path / "base.ext4"
    base.write_bytes(bytes(4096))
    root = _qcow2(tmp_path / "root.qcow2", base)
    disk = _qcow2(tmp_path / "d-a.qcow2", root)
    assert disk_io.drive_options(vm, disk, "qcow2", "unsafe") == (
        ",file.drop-cache=off,file.inline-max=65536"
        ",backing.file.drop-cache=off,backing.file.inline-max=65536"
        ",backing.backing.file.drop-cache=off"
        ",backing.backing.file.inline-max=65536"
    )


def test_a_header_the_guest_wrote_is_data(
    qemu: Path, vm: VMInfo, tmp_path: Path
) -> None:
    disk = _qcow2(tmp_path / "disk1.img", tmp_path / "elsewhere")
    assert disk_io.drive_options(vm, disk, "raw", "unsafe") == (
        ",file.drop-cache=off,file.inline-max=65536"
    )


@pytest.mark.parametrize("cache", ["none", "directsync"])
def test_native_aio_without_the_page_cache(
    qemu: Path, vm: VMInfo, tmp_path: Path, cache: str
) -> None:
    disk = tmp_path / "disk1.img"
    assert disk_io.drive_options(vm, disk, "raw", cache) == ",aio=native"


@pytest.mark.parametrize("cache", ["unsafe", "writeback", "writethrough"])
def test_no_native_aio_with_the_page_cache(
    qemu: Path, vm: VMInfo, tmp_path: Path, cache: str
) -> None:
    # QEMU refuses it there.
    disk = tmp_path / "disk1.img"
    assert "aio" not in disk_io.drive_options(vm, disk, "raw", cache)


def test_native_aio_on_the_main_loop_needs_preallocation(
    qemu: Path, vm: VMInfo, tmp_path: Path
) -> None:
    def options() -> str:
        return disk_io.drive_options(
            vm, tmp_path / "nvme0.img", "raw", "none", iothread=False
        )

    assert options() == ""
    vm.disk_prealloc = "falloc"
    assert options() == ",aio=native"


def test_nothing_is_inline_on_the_main_loop(
    qemu: Path, vm: VMInfo, tmp_path: Path
) -> None:
    options = disk_io.drive_options(
        vm, tmp_path / "nvme0.img", "raw", "unsafe", iothread=False
    )
    assert "inline" not in options


def test_another_qemu_gets_neither_addition(
    qemu: Path, vm: VMInfo, tmp_path: Path
) -> None:
    qemu.write_bytes(b"x" * 9000)
    assert disk_io.iothread_args(vm) == ["-object", "iothread,id=diskio"]
    assert disk_io.device_options(vm) == ",iothread=diskio"
    for cache in ("unsafe", "none"):
        options = disk_io.drive_options(
            vm, tmp_path / "disk1.img", "raw", cache
        )
        assert "inline" not in options
        assert "aio" not in options


@pytest.mark.parametrize("where", ["macos", "whpx"])
def test_other_hosts_are_left_alone(
    qemu: Path,
    vm: VMInfo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    if where == "macos":
        monkeypatch.setattr(disk_io, "is_macos", lambda: True)
    else:
        vm.backend = "whpx"
    assert disk_io.iothread_args(vm) == []
    assert disk_io.device_options(vm) == ""
    disk = tmp_path / "disk1.img"
    for cache in ("unsafe", "none"):
        assert disk_io.drive_options(vm, disk, "raw", cache) == ""
