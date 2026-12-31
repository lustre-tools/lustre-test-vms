"""vm.max_map_count: how many memory mappings one QEMU may have.

A forked guest's RAM is a private mapping of its template's RAM file.
Each range the guest reports free gets fresh memory mapped over it
(scripts/qemu-private-reporting.patch), which splits that mapping.  With
guest reclaim the ranges are as small as 32 KiB, so RAM can come to take
32 mappings per MiB.  The kernel's default limit is 65530: a 4 GiB guest
reached it in a simulation of random frees, and 1792, 2560 and 3072 MiB
ones peaked at about 31,000, 44,000 and 53,000.  At the limit the next
mmap fails, and QEMU aborts when that one was for a coroutine's stack.

``ltvm install`` raises the limit to 1048576, now and at boot, and
``ltvm doctor`` reports a lower one and ``--fix`` does the same.  That is
what Fedora, Arch and Ubuntu made their own default, and enough for any
guest of up to 31.5 GiB (32 GiB of mappings less QEMU_OWN); the queue's
have about 2.  A limit costs nothing until it is used.

A higher limit is never lowered.  One the host has now is left alone,
kept at boot or not, since what set it may not be a file ltvm can see.
At boot ltvm's file sorts ahead of the others, and systemd-sysctl lets the
last setting win; where another file sets the limit ltvm writes none, and
says so if that one is too low.

/proc/sys is read-only in most containers, where the limit is the
host's: there it is a note, not an issue.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .priv import atomic_write

SYSCTL = Path("/proc/sys/vm/max_map_count")
CONF = Path("/etc/sysctl.d/00-ltvm-map-count.conf")
# In precedence order: a file in an earlier directory masks one of the
# same name in a later one.
SYSCTL_DIRS = (
    Path("/etc/sysctl.d"),
    Path("/run/sysctl.d"),
    Path("/usr/local/lib/sysctl.d"),
    Path("/usr/lib/sysctl.d"),
    Path("/lib/sysctl.d"),
)
WANT = 1048576
# One per 32 KiB, the smallest range a guest reports free.
PER_MIB = 32
# QEMU's mappings beside RAM.  Most are pooled coroutines at two each, of
# which every disk adds 128 per vCPU: 13,568 for a 4 vCPU guest with 13
# disks.
QEMU_OWN = 16384
CONF_TEXT = (
    "# ltvm: a forked guest's QEMU can need 32 mappings per MiB of RAM,\n"
    "# and aborts when it can have no more.\n"
    f"vm.max_map_count = {WANT}\n"
)

_warned: set[str] = set()


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def current() -> int | None:
    """The limit now; None where there is none (macOS)."""
    try:
        return int(_read(SYSCTL))
    except ValueError:
        return None


def _setting(conf: Path) -> int | None:
    """What a sysctl.d file sets the limit to; its last line for it wins."""
    found = None
    for line in _read(conf).splitlines():
        key, _, value = line.partition("=")
        # A leading "-" only says that a failure may be ignored.
        key = key.strip().removeprefix("-").replace("/", ".")
        if key == "vm.max_map_count" and value.strip().isdecimal():
            found = int(value)
    return found


def _set_elsewhere() -> tuple[int, Path] | None:
    """What the host's other sysctl.d files set at boot, and which does.

    systemd-sysctl reads the files of all its directories by name, and
    the last setting wins.
    """
    files: dict[str, Path] = {}
    for d in reversed(SYSCTL_DIRS):
        files.update({p.name: p for p in d.glob("*.conf")})
    files.pop(CONF.name, None)
    found = None
    for name in sorted(files):
        value = _setting(files[name])
        if value is not None:
            found = value, files[name]
    return found


def problem() -> str | None:
    """What is wrong with the limit here, or None."""
    have = current()
    if have is None or have > WANT:
        return None
    if have < WANT:
        return (
            f"vm.max_map_count is {have}: a forked guest's QEMU can need "
            f"{PER_MIB} mappings per MiB of RAM, and aborts when it can "
            f"have no more"
        )
    if _set_elsewhere() is None and (_setting(CONF) or 0) < WANT:
        return (
            f"vm.max_map_count={have} is not kept at boot: no sysctl.d "
            f"file sets it"
        )
    return None


def left_alone() -> str | None:
    """Why the limit cannot be set from here, or None if it may be."""
    try:
        if not os.statvfs(SYSCTL).f_flag & os.ST_RDONLY:
            return None
    except OSError:
        return None
    return f"{SYSCTL} is read-only, as in a container: set it on the host"


def _set() -> bool:
    data = f"{WANT}\n"
    if os.geteuid() == 0:
        try:
            SYSCTL.write_text(data)
        except OSError:
            return False
        return True
    r = subprocess.run(
        ["sudo", "tee", str(SYSCTL)],
        input=data,
        text=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return r.returncode == 0


def apply() -> tuple[bool, str]:
    """Raise the limit now and at boot.  Returns (ok, what was done)."""
    if (current() or 0) < WANT and not _set():
        return False, f"could not write {WANT} to {SYSCTL}"
    done = f"vm.max_map_count={WANT}"
    if other := _set_elsewhere():
        value, where = other
        if value < WANT:
            return True, (
                f"{done} until the next boot, when {where} sets {value}: "
                f"raise it there"
            )
        return True, f"{done}, and {value} at boot ({where})"
    try:
        atomic_write(CONF, CONF_TEXT)
    except (OSError, RuntimeError) as e:
        return False, f"could not write {CONF}: {e}"
    return True, f"{done}, and at boot ({CONF})"


def doctor_report(fix: bool) -> tuple[list[str], list[str], int]:
    """(issue lines, note lines, failed repairs) for ``ltvm doctor``."""
    line = problem()
    if line is None:
        return [], [], 0
    if why := left_alone():
        return [], [f"note: {line}; left as is ({why})"], 0
    if not fix:
        return [f"{line}; --fix sets {WANT}"], [], 0
    ok, done = apply()
    if ok:
        return [line], [f"  fixed: {done}"], 0
    return [line], [f"  NOT fixed: {done}"], 1


def warn_fork(mem_mb: int) -> None:
    """Say, once per size, that a fork's QEMU may run out of mappings."""
    have = current()
    need = mem_mb * PER_MIB + QEMU_OWN
    if have is None or have >= need:
        return
    text = (
        f"warning: the QEMU of a forked {mem_mb} MiB guest may need {need} "
        f"mappings, and vm.max_map_count is {have}; at the limit it aborts. "
        f"`sudo ltvm doctor --fix` on the host raises it"
    )
    if text not in _warned:
        _warned.add(text)
        print(text, file=sys.stderr)
