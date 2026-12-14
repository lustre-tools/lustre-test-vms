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
report into a note.  A host where ksmtuned runs is left to it: ksmtuned
starts and stops the scanner with memory pressure, which costs no CPU
while memory is plentiful, so both suggest installing it.  It finds
guests by their command line, which launch_qemu shapes for it (see
``qemu_run.ksmtuned_visible``).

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
KSMTUNED_HINT = (
    "installing ksmtuned (apt/dnf install ksmtuned; systemctl enable "
    "--now ksmtuned) runs the scanner only under memory pressure"
)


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


def ksmtuned_installed() -> bool:
    return shutil.which("ksmtuned") is not None or any(
        Path(d, "ksmtuned.service").exists()
        for d in ("/usr/lib/systemd/system", "/lib/systemd/system")
    )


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
    """Whether install should turn KSM on here."""
    return running() is False and not left_alone() and not ksmtuned_active()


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
    # pages_to_scan first: run=1 starts scanning at the rate in force.
    if not _write({"pages_to_scan": str(PAGES_TO_SCAN), "run": "1"}):
        return False, f"could not turn on KSM in {KSM_DIR}"
    try:
        atomic_write(TMPFILES, TMPFILES_TEXT)
    except (OSError, subprocess.CalledProcessError) as e:
        return False, f"could not write {TMPFILES}: {e}"
    return (
        True,
        f"KSM on, scanning {PAGES_TO_SCAN} pages, and at boot ({TMPFILES})",
    )


def _tuned_note() -> list[str]:
    if ksmtuned_installed():
        return []
    return [f"note: KSM: {KSMTUNED_HINT}"]


def doctor_report(fix: bool) -> tuple[list[str], list[str], int]:
    """(issue lines, note lines, failed repairs) for ``ltvm doctor``."""
    state = running()
    if state is None or ksmtuned_active():
        return [], [], 0
    if state:
        return [], [f"KSM: on, sharing {saved_mb()} MiB of guest memory"], 0
    line = (
        "KSM is off: guests booted from one image cannot share their "
        "identical pages"
    )
    if left_alone():
        return [], [f"note: {line}; left as is ([host] ksm = leave)"], 0
    if not fix:
        return [f"{line}; --fix turns it on"], _tuned_note(), 0
    ok, done = apply()
    if ok:
        return [line], [f"  fixed: {done}", *_tuned_note()], 0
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
