"""Kernel same-page merging (KSM), which lets guests share their RAM.

Guests booted from one image hold mostly the same pages: the kernel,
libraries, the page cache of the same files.  With KSM on, the host
keeps one copy of each, and on 2026-12-03 sookie had about 40 GB free
with 30+ 3 GB rocky9 guests running that left it nearly full with KSM
off.  The kernel boots with it off, and neither Ubuntu 24.04 nor
AlmaLinux 9 installs anything that turns it on.

``ltvm install`` turns it on, now and at boot through a tmpfiles.d line,
and ``ltvm doctor`` reports it off and ``--fix`` does the same.  ``[host]
ksm = leave`` in /etc/ltvm.conf keeps a host's own choice and turns the
report into a note.

ksmtuned cannot run KSM for ltvm.  It counts guest memory only from
processes whose command line starts with ``qemu-system`` and holds
``-enable-kvm``, and ltvm starts ``/opt/qemu/bin/qemu-system-x86_64``
with ``-accel kvm``, so it sees no guests and switches KSM off within a
minute (sookie, 2026-12-14).  ``ltvm doctor`` reports an active ksmtuned,
and ``--fix`` and ``ltvm install`` stop and disable it before turning
KSM on.

The admission check does not see what KSM saves on its own: it counts
each guest at its ``-m``.  ``[memory] overcommit`` in /etc/ltvm.conf is
how an admin says how much KSM saves (see ``qemu_run.memory_budget``).
"""

from __future__ import annotations

import configparser
import os
import shutil
import subprocess
from pathlib import Path

from . import site_config
from .priv import atomic_write

KSM_DIR = Path("/sys/kernel/mm/ksm")
TMPFILES = Path("/etc/tmpfiles.d/ltvm-ksm.conf")
# The kernel's default, 100 pages every 20 ms, takes many minutes to
# scan a host full of guests.
PAGES_TO_SCAN = 1000
TMPFILES_TEXT = (
    "# ltvm: guests booted from one image share most of their pages.\n"
    "w /sys/kernel/mm/ksm/run - - - - 1\n"
    f"w /sys/kernel/mm/ksm/pages_to_scan - - - - {PAGES_TO_SCAN}\n"
)
OVERCOMMIT_HINT = "1.2-1.25"


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def running() -> bool | None:
    """Whether KSM is merging; None when the kernel has no KSM."""
    run = _read(KSM_DIR / "run")
    if run is None:
        return None
    return run == "1"


def saved_mb() -> int:
    """What merging saves now: pages_sharing pages, in MiB."""
    try:
        pages = int(_read(KSM_DIR / "pages_sharing") or 0)
    except ValueError:
        return 0
    return pages * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)


def ksmtuned_active() -> bool:
    exe = shutil.which("systemctl")
    if exe is None:
        return False
    try:
        r = subprocess.run(
            [exe, "is-active", "--quiet", "ksmtuned"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def left_alone() -> bool:
    """Whether /etc/ltvm.conf says ``[host] ksm = leave``."""
    parser = configparser.ConfigParser()
    try:
        parser.read(site_config.path())
        return parser.get("host", "ksm", fallback="").strip() == "leave"
    except configparser.Error:
        return False


def wanted() -> bool:
    """Whether install should turn KSM on here (and stop ksmtuned)."""
    if running() is None or left_alone():
        return False
    return running() is False or ksmtuned_active()


def _stop_ksmtuned() -> bool:
    exe = shutil.which("systemctl")
    if exe is None:
        return False
    cmd = [exe, "disable", "--now", "ksmtuned"]
    if os.geteuid() != 0:
        cmd = ["sudo", *cmd]
    r = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    return r.returncode == 0


def _write(values: dict[str, str]) -> bool:
    if os.geteuid() == 0:
        try:
            for name, value in values.items():
                (KSM_DIR / name).write_text(f"{value}\n")
        except OSError:
            return False
        return True
    for name, value in values.items():
        r = subprocess.run(
            ["sudo", "tee", str(KSM_DIR / name)],
            input=f"{value}\n",
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if r.returncode != 0:
            return False
    return True


def apply() -> tuple[bool, str]:
    """Turn KSM on now and at boot.  Returns (ok, what was done)."""
    stopped = ""
    if ksmtuned_active():
        if not _stop_ksmtuned():
            return False, "could not stop and disable ksmtuned"
        stopped = "ksmtuned stopped and disabled; "
    # pages_to_scan first: run=1 starts scanning at the rate in force.
    if not _write({"pages_to_scan": str(PAGES_TO_SCAN), "run": "1"}):
        return False, f"could not turn on KSM in {KSM_DIR}"
    try:
        atomic_write(TMPFILES, TMPFILES_TEXT)
    except (OSError, subprocess.CalledProcessError) as e:
        return False, f"could not write {TMPFILES}: {e}"
    return (
        True,
        f"{stopped}KSM on, scanning {PAGES_TO_SCAN} pages, and at boot "
        f"({TMPFILES})",
    )


def doctor_report(fix: bool) -> tuple[list[str], list[str], int]:
    """(issue lines, note lines, failed repairs) for ``ltvm doctor``."""
    state = running()
    if state is None:
        return [], [], 0
    if ksmtuned_active():
        line = (
            "ksmtuned is running: it cannot see ltvm's guests (it looks for "
            "qemu-system ... -enable-kvm) and so keeps KSM off"
        )
        action = "--fix stops it and turns KSM on"
    elif state:
        return [], [f"KSM: on, sharing {saved_mb()} MiB of guest memory"], 0
    else:
        line = (
            "KSM is off: guests booted from one image cannot share their "
            "identical pages"
        )
        action = "--fix turns it on"
    if left_alone():
        return [], [f"note: {line}; left as is ([host] ksm = leave)"], 0
    if not fix:
        return [f"{line}; {action}"], [], 0
    ok, done = apply()
    if ok:
        return [line], [f"  fixed: {done}"], 0
    return [line], [f"  NOT fixed: {done}"], 1


def shortfall_hint(overcommit: float) -> list[str]:
    """Lines for a memory refusal, telling an admin what KSM could give.

    Nothing once ``[memory] overcommit`` is set: the admin has decided.
    """
    if overcommit != 1.0:
        return []
    state = running()
    if state is None:
        return []
    conf = site_config.path()
    if state:
        return [
            f"KSM shares {saved_mb()} MiB of guest memory here, which this "
            f"count does not see; an admin can allow for it with "
            f"[memory] overcommit = {OVERCOMMIT_HINT} in {conf}"
        ]
    return [
        "KSM is off, so guests share none of their identical pages; an "
        "admin can turn it on with `sudo ltvm doctor --fix` and then set "
        f"[memory] overcommit = {OVERCOMMIT_HINT} in {conf}"
    ]
