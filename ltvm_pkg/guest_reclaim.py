"""--guest-reclaim: the guest gives back the memory it has free.

Free page reporting (page_reporting.py) hands the host only free blocks
of 2 MiB.  A test guest's free memory is fragmented, mostly by Lustre's
slab, so a guest with 1 GB free had about half of it in smaller blocks,
which the host kept along with their stale contents.  Two guest kernel
arguments take that back:

- ``page_reporting.page_reporting_order=3`` reports free blocks down to
  32 KiB.  Only with the reporting balloon.
- ``init_on_free=1`` zeroes each page as it is freed, so KSM's zero page
  merging (use_zero_pages) takes back whatever is still left.  Only for
  a guest KSM may merge (not --no-ksm or shared RAM), on a host where
  KSM runs or ksmtuned may start it, checked at each start.

On Sookie's review suites with KSM on, a 2 GiB guest held 27% of its
-m with both, against 47% without; a cluster node 22% against 28%.
DAMON_RECLAIM, which pages out idle page
cache, made the hold worse, not better: see the design docs,
plans/ltvm-test-time/data/sookie-reclaim-1214.

A kernel whose modules.builtin.modinfo lacks page_reporting_order does
not get it; one without that file (rocky8's 4.18) gets both, and
ignores what it does not know.  The user's --kernel-args come after
these, so either can be overridden there.

``init_on_free`` has an option of its own, because it costs a guest most
of its boot: the kernel zeroes all of its memory once as it starts.  A
4 GiB rocky9 guest was up in 13.5 s with it and in 4.0 s without.
``--no-init-on-free`` leaves it out, for a VM that will be rebooted over
and over, and ``--init-on-free`` puts it in whatever KSM does.

``[memory] guest_reclaim = off`` in /etc/ltvm.conf turns it off for
every VM that does not say otherwise (``--guest-reclaim``).  On macOS
it is only the reporting order, and like the balloon needs ltvm's QEMU.
"""

from __future__ import annotations

import configparser
import sys
from pathlib import Path

from . import host_ksm, mac_host, page_reporting, site_config
from .host_setup import is_macos
from .vm_state import VMInfo

DEFAULT = True

REPORTING_ORDER = "page_reporting.page_reporting_order=3"
INIT_ON_FREE = "init_on_free=1"

# What a kernel's modules.builtin.modinfo holds when it can take the
# reporting order on its command line.
_HAS_ORDER = b"page_reporting.parm=page_reporting_order"


def site_default() -> bool:
    """``[memory] guest_reclaim`` in /etc/ltvm.conf, or DEFAULT."""
    try:
        parser = site_config.load()
        return parser.getboolean("memory", "guest_reclaim", fallback=DEFAULT)
    except (configparser.Error, ValueError):
        return DEFAULT


def label(value: bool | None) -> str:
    return "default" if value is None else ("on" if value else "off")


def wanted(vm: VMInfo) -> bool:
    """Whether *vm* gets the reclaim arguments at this start.

    On macOS it follows the reporting balloon, which needs ltvm's own
    QEMU there.  A VM that asked for it by name gets a note when that is
    missing; one that only inherits the site default does not.
    """
    on = site_default() if vm.guest_reclaim is None else vm.guest_reclaim
    if not on:
        return False
    if is_macos() and not page_reporting.macos_qemu_releases(vm.arch):
        if vm.guest_reclaim:
            print(
                "note: --guest-reclaim needs ltvm's own QEMU on macOS "
                "(ltvm doctor --fix)",
                file=sys.stderr,
            )
        return False
    return True


def _modinfo(vm: VMInfo) -> bytes | None:
    """The VM kernel's modules.builtin.modinfo, None if it has none."""
    if not vm.kernel or not vm.kver:
        return None
    path = (
        Path(vm.kernel).parent
        / "modules"
        / "lib"
        / "modules"
        / vm.kver
        / "modules.builtin.modinfo"
    )
    try:
        return path.read_bytes()
    except OSError:
        return None


def _ksm_may_run() -> bool:
    """Whether KSM runs now, or ksmtuned may start it."""
    return bool(host_ksm.running()) or host_ksm.ksmtuned_installed()


def active(cmdline: str) -> bool:
    """Whether a kernel command line gives the guest both arguments, at
    their value or a stronger one; the last of each wins, as in the
    kernel.  On macOS, which merges no zero pages, the reporting order
    alone is guest reclaim."""
    last = {}
    for word in cmdline.split():
        key, eq, value = word.partition("=")
        if eq:
            last[key] = value
    try:
        order = int(last.get(REPORTING_ORDER.partition("=")[0], ""))
    except ValueError:
        return False
    zero = last.get(INIT_ON_FREE.partition("=")[0], "").lower()
    if is_macos():
        return order <= 3
    return order <= 3 and (zero[:1] in ("1", "y", "t") or zero == "on")


def expected(vm: VMInfo) -> bool:
    """Whether *vm* boots with both arguments, and the reporting
    balloon, at its next start."""
    return page_reporting.wanted(vm) and active(
        f"{kernel_args(vm)} {vm.kernel_args or ''}"
    )


def booted_with(pid: int, proc: Path = Path("/proc")) -> bool:
    """Whether the QEMU *pid* booted its guest with both arguments and
    the reporting balloon."""
    if is_macos():
        argv = [a.encode() for a in mac_host.argv(pid)]
    else:
        try:
            argv = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        except OSError:
            return False
    if page_reporting.DEVICE.encode() not in argv:
        return False
    for flag, value in zip(argv, argv[1:]):
        if flag == b"-append":
            return active(value.decode(errors="replace"))
    return False


def _zero_freed(vm: VMInfo, reclaim: bool) -> bool:
    """Whether *vm* boots with INIT_ON_FREE: as it asked, else with
    guest reclaim where KSM may merge the zeroed pages."""
    if vm.init_on_free is not None:
        return vm.init_on_free
    return reclaim and not vm.backend and not vm.unmerged_ram and _ksm_may_run()


def kernel_args(vm: VMInfo) -> str:
    """The arguments *vm* gets, with a leading space, or ""."""
    reclaim = wanted(vm)
    parts = []
    if reclaim and page_reporting.wanted(vm):
        info = _modinfo(vm)
        if info is None or _HAS_ORDER in info:
            parts.append(REPORTING_ORDER)
    if _zero_freed(vm, reclaim):
        parts.append(INIT_ON_FREE)
    return "".join(f" {p}" for p in parts)
