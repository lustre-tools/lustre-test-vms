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
every VM that does not say otherwise (``--page-reporting``).  Linux
only: it has not been measured on macOS.
"""

from __future__ import annotations

import configparser
import sys

from . import site_config
from .host_setup import is_macos
from .vm_state import VMInfo

DEFAULT = True
DEVICE_ID = "balloon0"
DEVICE = f"virtio-balloon-pci,id={DEVICE_ID},free-page-reporting=on,deflate-on-oom=on"


def site_default() -> bool:
    """``[memory] page_reporting`` in /etc/ltvm.conf, or DEFAULT."""
    parser = configparser.ConfigParser()
    try:
        parser.read(site_config.path())
        return parser.getboolean("memory", "page_reporting", fallback=DEFAULT)
    except (configparser.Error, ValueError):
        return DEFAULT


def label(value: bool | None) -> str:
    return "default" if value is None else ("on" if value else "off")


def wanted(vm: VMInfo) -> bool:
    """Whether *vm* gets the reporting balloon at this start.

    A VM that asked for it by name gets a note on macOS; one that only
    inherits the site default does not.
    """
    on = site_default() if vm.page_reporting is None else vm.page_reporting
    if not on:
        return False
    if vm.backend:
        from . import whpx

        features = whpx.qemu_features()
        if vm.shared_ram and "shmrdma-reclaim" not in features:
            if vm.page_reporting:
                print(
                    "note: Windows shared RAM page reporting needs a newer ltvm QEMU",
                    file=sys.stderr,
                )
            return False
        if "ram-discard" in features:
            return True
        if vm.page_reporting:
            print(
                "note: --page-reporting needs ltvm's QEMU for Windows; the one in "
                "use cannot give memory back",
                file=sys.stderr,
            )
        return False
    if is_macos():
        if vm.page_reporting:
            print(
                "note: --page-reporting does nothing on macOS",
                file=sys.stderr,
            )
        return False
    return True


def qemu_args(vm: VMInfo) -> list[str]:
    return ["-device", DEVICE] if wanted(vm) else []
