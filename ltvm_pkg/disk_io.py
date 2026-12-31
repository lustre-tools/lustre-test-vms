"""How QEMU does a VM's disk I/O on Linux.

The virtio-blk disks share one iothread, so their I/O runs beside the
main loop, which holds QEMU's big lock and serves everything else.  One
thread is plenty: a page cache request takes it 2 to 15 us.  A thread per
disk would be several hundred on a host with 60 guests of 7 disks.

On that thread, QEMU does cached requests of up to INLINE_MAX itself
rather than hand each to a worker thread (inline-max, a patch of ltvm's
in scripts/qemu/).  Such a write can block while the host throttles
writers, which must never happen on the main loop, so NVMe disks, which
cannot leave it, go without.

When a guest starts running after a migration, and a restore, a fork and
the end of a snapshot are each one, QEMU drops its disks' files from the
page cache, in case another host changed them.  None has, and the files
include the base image and the template that other guests read, so
drop-cache=off keeps them.

O_DIRECT requests (cache none and directsync) go to the kernel's native
AIO, where QEMU was built with libaio, for less than half the CPU time
worker threads take.  Its io_submit() can block too, while the file system
allocates blocks, so an NVMe disk gets it only when it is preallocated.
io_uring is as fast, but EL9 and EL10 turn it off by sysctl, and a QEMU
built with it moves its whole event loop to it.  QEMU falls back to worker
threads, with a warning, when the host is out of AIO contexts
(fs.aio-max-nr has room for about 32 such VMs by default).

A snapshot or a fork's template records none of this: either side of a
restore may have it or not.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from .host_setup import is_macos
from .image_store import overlay_backing_file
from .vm_state import VMInfo, qemu_binary_for_arch, qemu_mentions

IOTHREAD = "diskio"
# Above 64 KiB the copy costs more than the worker does.
INLINE_MAX = 64 << 10
_DIRECT = ("none", "directsync")


def _applies(vm: VMInfo) -> bool:
    # A Windows QEMU has none of it.  On a Mac it is untested.
    return not (vm.backend or is_macos())


def iothread_args(vm: VMInfo) -> list[str]:
    """The iothread, which takes no PCI slot."""
    return ["-object", f"iothread,id={IOTHREAD}"] if _applies(vm) else []


def device_options(vm: VMInfo) -> str:
    """What a virtio-blk ``-device`` of *vm* ends with."""
    return f",iothread={IOTHREAD}" if _applies(vm) else ""


def drive_options(
    vm: VMInfo, disk: Path, fmt: str, cache: str, *, iothread: bool = True
) -> str:
    """What the ``-drive`` of *disk* ends with."""
    if not _applies(vm):
        return ""
    qemu = qemu_binary_for_arch(vm.arch)
    if cache in _DIRECT:
        native = iothread or vm.disk_prealloc
        if native and qemu_mentions(qemu, b"libaio.so.1"):
            return ",aio=native"
        return ""
    options = ["drop-cache=off"]
    if iothread and qemu_mentions(qemu, b"inline-max"):
        options.append(f"inline-max={INLINE_MAX}")
    return "".join(
        f",{node}.{option}"
        for node in _file_nodes(disk, fmt)
        for option in options
    )


def _file_nodes(disk: Path, fmt: str) -> Iterator[str]:
    """What QEMU calls *disk*'s file and those of its backing images, none
    of which take the options of the file on top."""
    yield "file"
    # A raw disk holds what the guest wrote, a qcow2 header included.
    backing = overlay_backing_file(disk) if fmt == "qcow2" else None
    node = ""
    while backing is not None:
        node += "backing."
        yield f"{node}file"
        backing = overlay_backing_file(backing)
