"""Kernel same-page merging (KSM), which lets guests share their RAM.

Guests booted from one image hold mostly the same pages: the kernel,
libraries, the page cache of the same files.  With KSM on, the host
keeps one copy of each, and on 2026-12-03 sookie had about 40 GB free
with 30+ 3 GB rocky9 guests running that left it nearly full with KSM
off.  The kernel boots with it off; Ubuntu's qemu-kvm turns it on, but
at 100 pages every 200 ms, which never caught up with 16 2 GiB guests
on Sookie (2026-12-14: no merging at all).

Being on is not enough: KSM merges only what it has scanned, so it is
only as good as its scan rate.  ``ltvm install`` and ``ltvm doctor
--fix`` set, now and at boot:

- ``advisor_mode=scan-time`` where the kernel has it (6.9, and Ubuntu's
  6.8): the kernel then sizes each pass to finish a full scan in
  ``advisor_target_scan_time`` (200 s).  ``pages_to_scan`` cannot be
  written while the advisor runs.  Without it, ``pages_to_scan`` is
  sized to scan the host's whole memory in ``SCAN_TARGET_S`` at the
  current ``sleep_millisecs``.
- ``use_zero_pages=1``: a guest's zero pages map the kernel's zero page.
- ``run=1``, last, so the scanner starts with the settings above.

Boot is a tmpfiles.d file, written only for what other tmpfiles.d files
do not already set the same way, and not rewritten when it already says
what is wanted (a hand-written one included).  ``ltvm doctor`` reports
KSM off, a full scan of the guests' resident memory (the host's memory
when none runs) taking longer than ``SLOW_SCAN_S``, zero pages not
merged, and settings not kept at boot, whoever started KSM.

``[host] ksm = leave`` in /etc/ltvm.conf keeps a host's own choice and
turns the reports into notes.  A host where ksmtuned runs is left to it,
with a note saying what ltvm would have set: ksmtuned writes ``run`` and
``pages_to_scan`` itself (the advisor would make the second fail), and
starts and stops the scanner with memory pressure, which costs no CPU
while memory is plentiful, so both suggest installing it.  It finds
guests by their command line, which launch_qemu shapes for it (see
``qemu_run.ksmtuned_visible``).

The admission check does not see what KSM saves on its own: it counts
each guest at its ``-m``.  ``[memory] overcommit`` in /etc/ltvm.conf is
how an admin says how much KSM saves (see ``host_memory.memory_budget``).
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from . import site_config
from .priv import atomic_write

KSM_DIR = Path("/sys/kernel/mm/ksm")
TMPFILES = Path("/etc/tmpfiles.d/ltvm-ksm.conf")
# In precedence order: a file in an earlier directory masks one of the
# same name in a later one.
TMPFILES_DIRS = (
    Path("/etc/tmpfiles.d"),
    Path("/run/tmpfiles.d"),
    Path("/usr/local/lib/tmpfiles.d"),
    Path("/usr/lib/tmpfiles.d"),
    Path("/lib/tmpfiles.d"),
)
PROC = Path("/proc")
# A full scan should take about what the advisor aims for by default,
# and doctor calls one taking longer than SLOW_SCAN_S too slow.
SCAN_TARGET_S = 200
SLOW_SCAN_S = 300
# Bounds on pages_to_scan without the advisor: the old fixed value, and
# the advisor's own default ceiling.
MIN_PAGES_TO_SCAN = 1000
MAX_PAGES_TO_SCAN = 30000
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


def _read_int(name: str, default: int = 0) -> int:
    try:
        return int(_read(KSM_DIR / name) or default)
    except ValueError:
        return default


def _page_size() -> int:
    return os.sysconf("SC_PAGE_SIZE")


# Runs a command with all its anonymous memory open to KSM, mapped now or
# later (PR_SET_MEMORY_MERGE).  Page reporting maps a fork's freed RAM
# anew, without the MADV_MERGEABLE its memory backend asked for.  Linux
# before 6.7 drops the setting at the exec, or does not have it.
MERGE_ALL = (
    sys.executable,
    "-ISc",
    "import ctypes, os, sys\n"
    "ctypes.CDLL(None).prctl(67, 1, 0, 0, 0)\n"
    "os.execvp(sys.argv[1], sys.argv[1:])",
)


def running() -> bool | None:
    """Whether KSM is merging; None when the kernel has no KSM."""
    run = _read(KSM_DIR / "run")
    if run is None:
        return None
    return run == "1"


def saved_mb() -> int:
    """What merging saves now: pages_sharing pages, in MiB."""
    return _read_int("pages_sharing") * _page_size() // (1024 * 1024)


def advisor_present() -> bool:
    return (KSM_DIR / "advisor_mode").exists()


def _selected(value: str) -> str:
    """``none [scan-time]`` -> ``scan-time``; a plain value as is."""
    if "[" in value:
        return value.split("[", 1)[1].split("]", 1)[0]
    return value


def advisor_on() -> bool:
    return _selected(_read(KSM_DIR / "advisor_mode") or "") == "scan-time"


def host_pages() -> int:
    """The host's memory in pages: what guests could fill."""
    try:
        for line in (PROC / "meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024 // _page_size()
    except (OSError, ValueError, IndexError):
        pass
    return 0


def guest_pages(qemus: Iterable[int] | None = None) -> int:
    """Resident pages of every QEMU on the host, ltvm's or not (*qemus*,
    when the caller has their pids)."""
    total_kb = 0
    try:
        pids = (
            [p for p in PROC.iterdir() if p.name.isdigit()]
            if qemus is None
            else [PROC / str(pid) for pid in qemus]
        )
    except OSError:
        return 0
    for pid in pids:
        comm = _read(pid / "comm") or ""
        if not (comm.startswith("qemu-system") or comm == "qemu-kvm"):
            continue
        try:
            for line in (pid / "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total_kb += int(line.split()[1])
                    break
        except (OSError, ValueError, IndexError):
            continue
    return total_kb * 1024 // _page_size()


def pages_to_scan_for(pages: int, sleep_ms: int) -> int:
    """pages_to_scan that scans *pages* in SCAN_TARGET_S, bounded."""
    want = math.ceil(pages * max(sleep_ms, 1) / (1000 * SCAN_TARGET_S))
    return max(MIN_PAGES_TO_SCAN, min(MAX_PAGES_TO_SCAN, want))


def desired() -> dict[str, str]:
    """What ltvm sets, in the order it writes them: run last."""
    want: dict[str, str] = {}
    if advisor_present():
        want["advisor_mode"] = "scan-time"
    else:
        sleep_ms = _read_int("sleep_millisecs", 20)
        want["pages_to_scan"] = str(pages_to_scan_for(host_pages(), sleep_ms))
    if (KSM_DIR / "use_zero_pages").exists():
        want["use_zero_pages"] = "1"
    want["run"] = "1"
    return want


def _equivalent(name: str, want: str, have: str | None) -> bool:
    if have is None:
        return False
    if name == "advisor_mode":
        return _selected(have) == want
    if name == "pages_to_scan":
        try:
            return int(have) >= int(want)
        except ValueError:
            return False
    return have == want


def live_gaps(want: dict[str, str]) -> dict[str, str]:
    """The settings of *want* the kernel does not have now."""
    return {
        name: value
        for name, value in want.items()
        if not _equivalent(name, value, _read(KSM_DIR / name))
    }


def _tmpfiles_settings(path: Path) -> dict[str, str]:
    """KSM values a tmpfiles.d file writes; the first line for a name wins."""
    text = _read(path)
    if not text:
        return {}
    prefix = f"{KSM_DIR}/"
    found: dict[str, str] = {}
    for line in text.splitlines():
        fields = line.split(maxsplit=6)
        if len(fields) < 7 or not fields[0].startswith("w"):
            continue
        if fields[1].startswith(prefix):
            found.setdefault(fields[1][len(prefix) :], fields[6].strip())
    return found


def _other_boot_settings() -> dict[str, tuple[str, Path]]:
    """What tmpfiles.d files other than ltvm's set at boot, and where.

    systemd-tmpfiles reads files by name across its directories, an
    earlier directory masking a later one's file of the same name, and
    applies the first line it reads for a path.
    """
    files: dict[str, Path] = {}
    for d in TMPFILES_DIRS:
        try:
            names = sorted(p.name for p in d.iterdir())
        except OSError:
            continue
        for name in names:
            if name.endswith(".conf") and name != TMPFILES.name:
                files.setdefault(name, d / name)
    found: dict[str, tuple[str, Path]] = {}
    for name in sorted(files):
        for key, value in _tmpfiles_settings(files[name]).items():
            found.setdefault(key, (value, files[name]))
    return found


def boot_plan(want: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """(what ltvm's tmpfiles.d file must set, notes on conflicts).

    A setting another file already writes the same way is left to it,
    since two lines for one path make systemd-tmpfiles log an error.
    One it writes differently from a file that sorts first wins.
    """
    others = _other_boot_settings()
    ours: dict[str, str] = {}
    conflicts: list[str] = []
    for name, value in want.items():
        if name not in others:
            ours[name] = value
            continue
        have, where = others[name]
        if _equivalent(name, value, have):
            continue
        if where.name < TMPFILES.name:
            conflicts.append(
                f"{where} sets {name}={have} at boot, ahead of ltvm's {value}"
            )
        else:
            ours[name] = value
    return ours, conflicts


def boot_gaps(want: dict[str, str]) -> dict[str, str]:
    """The settings ltvm's tmpfiles.d file should set but does not."""
    ours, _ = boot_plan(want)
    have = _tmpfiles_settings(TMPFILES)
    return {
        name: value
        for name, value in ours.items()
        if not _equivalent(name, value, have.get(name))
    }


def tmpfiles_text(settings: dict[str, str]) -> str:
    lines = [
        "# ltvm: guests booted from one image share most of their pages.\n"
    ]
    lines += [
        f"w {KSM_DIR}/{name} - - - - {v}\n" for name, v in settings.items()
    ]
    return "".join(lines)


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


def left_alone() -> str | None:
    """Why /etc/ltvm.conf keeps ltvm from changing KSM, or None."""
    return site_config.leave_reason("ksm")


def _settings(values: dict[str, str]) -> str:
    return ", ".join(f"{name}={value}" for name, value in values.items())


def ksmtuned_note() -> str | None:
    """What ltvm would set on a ksmtuned host, or None if nothing."""
    gaps = live_gaps(desired())
    # ksmtuned owns these two.
    gaps.pop("run", None)
    gaps.pop("pages_to_scan", None)
    if not gaps:
        return None
    return (
        f"note: KSM is run by ksmtuned, so ltvm leaves it; it would "
        f"set {_settings(gaps)}"
    )


def wanted() -> bool:
    """Whether KSM here is not as install would set it."""
    if running() is None or ksmtuned_active():
        return False
    want = desired()
    return bool(live_gaps(want) or boot_gaps(want))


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
    """Set KSM up now and at boot.  Returns (ok, what was done)."""
    want = desired()
    gaps = live_gaps(want)
    if gaps and not _write(gaps):
        return False, f"could not set {_settings(gaps)} in {KSM_DIR}"
    ours, conflicts = boot_plan(want)
    have = _tmpfiles_settings(TMPFILES)
    if any(not _equivalent(n, v, have.get(n)) for n, v in ours.items()):
        try:
            atomic_write(TMPFILES, tmpfiles_text(ours))
        except (OSError, RuntimeError) as e:
            return False, f"could not write {TMPFILES}: {e}"
    done = f"set {_settings(want)}, now and at boot"
    if conflicts:
        done += f"; but {'; '.join(conflicts)}"
    return True, done


def _duration(secs: float) -> str:
    if secs < 120:
        return f"{secs:.0f} s"
    if secs < 7200:
        return f"{secs / 60:.0f} min"
    return f"{secs / 3600:.1f} h"


def scan_estimate(pages: int) -> tuple[float, str]:
    """(seconds for a full scan of *pages*, how KSM paces itself)."""
    sleep_ms = max(_read_int("sleep_millisecs", 20), 1)
    if advisor_on():
        most = max(_read_int("advisor_max_pages_to_scan", MAX_PAGES_TO_SCAN), 1)
        target = _read_int("advisor_target_scan_time", SCAN_TARGET_S)
        secs = max(float(target), pages * sleep_ms / (1000 * most))
        return secs, (
            f"the scan-time advisor, at most {most} pages every {sleep_ms} ms"
        )
    per_pass = _read_int("pages_to_scan")
    if per_pass <= 0:
        return math.inf, f"0 pages every {sleep_ms} ms"
    secs = pages * sleep_ms / (1000 * per_pass)
    rate_mb = per_pass * 1000 / sleep_ms * _page_size() / (1024 * 1024)
    return secs, (
        f"{per_pass} pages every {sleep_ms} ms, about {rate_mb:.0f} MiB/s"
    )


def _scan_basis() -> tuple[int, str]:
    guests = guest_pages()
    if guests:
        what = "the guests' resident"
    else:
        guests = host_pages()
        what = "the host's (no guests running)"
    gib = guests * _page_size() / (1 << 30)
    return guests, f"{what} {gib:.1f} GiB"


def problems() -> list[str]:
    """What keeps KSM from keeping up, on a host where it is on."""
    found = []
    pages, basis = _scan_basis()
    secs, how = scan_estimate(pages)
    if secs > SLOW_SCAN_S:
        found.append(
            f"KSM is too slow to keep up: at {how}, a full scan of "
            f"{basis} takes about {_duration(secs)}"
        )
    if _read(KSM_DIR / "use_zero_pages") == "0":
        found.append(
            "KSM leaves guests' zero pages unmerged (use_zero_pages=0)"
        )
    gaps = boot_gaps(desired())
    if gaps:
        found.append(
            f"KSM's settings are not kept at boot: no tmpfiles.d line sets "
            f"{_settings(gaps)}"
        )
    return found


def _tuned_note() -> list[str]:
    if ksmtuned_installed():
        return []
    return [f"note: KSM: {KSMTUNED_HINT}"]


def doctor_report(fix: bool) -> tuple[list[str], list[str], int]:
    """(issue lines, note lines, failed repairs) for ``ltvm doctor``."""
    state = running()
    if state is None:
        return [], [], 0
    if ksmtuned_active():
        note = ksmtuned_note()
        return [], [note] if note else [], 0
    if state:
        found = problems()
        if not found:
            pages, basis = _scan_basis()
            secs, _ = scan_estimate(pages)
            return (
                [],
                [
                    f"KSM: on, sharing {saved_mb()} MiB of guest memory; a full "
                    f"scan of {basis} takes about {_duration(secs)}"
                ],
                0,
            )
        hint = "corrects it"
    else:
        found = [
            "KSM is off: guests booted from one image cannot share their "
            "identical pages"
        ]
        hint = "turns it on"
    if why := left_alone():
        return [], [f"note: {line}; left as is ({why})" for line in found], 0
    if not fix:
        return [f"{line}; --fix {hint}" for line in found], _tuned_note(), 0
    ok, done = apply()
    if ok:
        return found, [f"  fixed: {done}", *_tuned_note()], 0
    return found, [f"  NOT fixed: {done}"], 1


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
