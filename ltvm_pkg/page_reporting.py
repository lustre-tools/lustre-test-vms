"""--page-reporting: the guest hands the memory it frees back to the host.

A guest that frees memory (page cache dropped, test files deleted,
processes gone) otherwise keeps it on the host: QEMU faulted it in, and
KSM merges it only if its stale contents happen to match another page.
With a virtio-balloon device that has ``free-page-reporting=on``, the
guest kernel tells QEMU about free blocks of 2 MiB (pageblock_order on
x86_64) and QEMU discards them with MADV_DONTNEED; the guest takes them
back with an ordinary fault when it next allocates them.

The balloon is never inflated: the guest keeps all of its ``-m``.
``deflate-on-oom=on`` lets the guest take back anything a hand-made
``balloon`` QMP command took, before its OOM killer would run.  The
rocky9 and rocky10 guest kernels have ``CONFIG_PAGE_REPORTING=y`` and
``virtio_balloon`` as a module, which udev loads when the device
appears.

``[memory] page_reporting = off`` in /etc/ltvm.conf turns it off for
every VM that does not say otherwise (``--page-reporting``).

On macOS the discard frees nothing, so ltvm's QEMU there swaps the
range for fresh memory instead (shmrdma/macos/qemu-hvf-release-ram.patch),
and a VM on any other QEMU goes without.  recovery-small 1 to 28 on a
1792 MiB fork held 824 MiB on average with it and 1017 without, and 847
against 1193 at the end.
"""

from __future__ import annotations

import configparser
import functools
import mmap
import sys

from . import site_config
from .host_setup import is_macos
from .vm_state import VMInfo, qemu_binary_for_arch

DEFAULT = True
DEVICE = (
    "virtio-balloon-pci,id=balloon0,free-page-reporting=on,deflate-on-oom=on"
)
# A message of the patch that makes it work on macOS; it has no property.
_RELEASES = b"hvf: could not release guest RAM"


def site_default() -> bool:
    """``[memory] page_reporting`` in /etc/ltvm.conf, or DEFAULT."""
    try:
        parser = site_config.load()
        return parser.getboolean("memory", "page_reporting", fallback=DEFAULT)
    except (configparser.Error, ValueError):
        return DEFAULT


@functools.cache
def _has_release(qemu: str) -> bool:
    try:
        with (
            open(qemu, "rb") as f,
            mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as image,
        ):
            return image.find(_RELEASES) != -1
    except (OSError, ValueError):
        return False


def macos_qemu_releases(arch: str) -> bool:
    """Whether a Mac's QEMU for *arch* gives reported memory back."""
    return _has_release(qemu_binary_for_arch(arch))


def label(value: bool | None) -> str:
    return "default" if value is None else ("on" if value else "off")


def wanted(vm: VMInfo) -> bool:
    """Whether *vm* gets the reporting balloon at this start.

    On macOS it takes ltvm's own QEMU, since QEMU's discard frees
    nothing there.  A VM that asked for it by name gets a note when that
    is missing; one that only inherits the site default does not.
    """
    on = site_default() if vm.page_reporting is None else vm.page_reporting
    if not on:
        return False
    if vm.backend:
        return True
    if is_macos() and not macos_qemu_releases(vm.arch):
        if vm.page_reporting:
            print(
                "note: --page-reporting needs ltvm's own QEMU on macOS "
                "(ltvm doctor --fix)",
                file=sys.stderr,
            )
        return False
    return True


def qemu_args(vm: VMInfo) -> list[str]:
    return ["-device", DEVICE] if wanted(vm) else []
