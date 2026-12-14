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
these, so either can be overridden there (``init_on_free=0``).

``[memory] guest_reclaim = off`` in /etc/ltvm.conf turns it off for
every VM that does not say otherwise (``--guest-reclaim``).  Linux
only, like the reporting balloon: it has not been measured on macOS.
"""

from __future__ import annotations

import configparser
import sys
from pathlib import Path

from . import host_ksm, page_reporting, site_config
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
    parser = configparser.ConfigParser()
    try:
        parser.read(site_config.path())
        return parser.getboolean("memory", "guest_reclaim", fallback=DEFAULT)
    except (configparser.Error, ValueError):
        return DEFAULT


def label(value: bool | None) -> str:
    return "default" if value is None else ("on" if value else "off")


def wanted(vm: VMInfo) -> bool:
    """Whether *vm* gets the reclaim arguments at this start.

    A VM that asked for it by name gets a note on macOS; one that only
    inherits the site default does not.
    """
    on = site_default() if vm.guest_reclaim is None else vm.guest_reclaim
    if not on:
        return False
    if is_macos():
        if vm.guest_reclaim:
            print(
                "note: --guest-reclaim does nothing on macOS",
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


def kernel_args(vm: VMInfo) -> str:
    """The arguments *vm* gets, with a leading space, or ""."""
    if not wanted(vm):
        return ""
    parts = []
    if page_reporting.wanted(vm):
        info = _modinfo(vm)
        if info is None or _HAS_ORDER in info:
            parts.append(REPORTING_ORDER)
    if not vm.unmerged_ram and _ksm_may_run():
        parts.append(INIT_ON_FREE)
    return "".join(f" {p}" for p in parts)
