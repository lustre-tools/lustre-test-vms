# SPDX-License-Identifier: BSD-3-Clause
"""Run inside the guest. The host may have disconnected before we start."""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
from contextlib import suppress
from pathlib import Path
from typing import Any

SOURCE = Path(
    "/sys/devices/system/clocksource/clocksource0/current_clocksource"
)
PARAMS = Path("/sys/module/ltvm_clock/parameters")
IPV4 = Path("/proc/sys/net/ipv4")
STATE = Path("/run/ltvm-clock.json")
ACTIVE = Path("/run/ltvm-clock.active")
LOCK_FD = 9
KEEPALIVE = ("tcp_keepalive_time", "tcp_keepalive_intvl")
SERVICES = {
    "chronyd",
    "chrony",
    "systemd-timesyncd",
    "ntp",
    "ntpd",
    "ntpsec",
    "openntpd",
    "phc2sys",
    "ptp4l",
    "timemaster",
}


def command(*args: str) -> str:
    return subprocess.check_output(
        args, text=True, timeout=30, pass_fds=(LOCK_FD,)
    ).strip()


def check_timers() -> None:
    online = Path("/sys/devices/system/cpu/online").read_text()
    timers = Path("/proc/timer_list").read_text()
    cpus = set()
    for group in online.strip().split(","):
        bounds = group.split("-")
        cpus.update(range(int(bounds[0]), int(bounds[-1]) + 1))
    for mask in re.findall(
        r"(?m)^tick_broadcast(?:_oneshot)?_mask: (.+)$", timers
    ):
        if int(mask.replace(",", ""), 16):
            raise RuntimeError("--virtual-clock cannot use broadcast timers")
    high = set()
    local = set()
    for block in re.split(r"(?m)^(?=cpu:|Tick Device:)", timers):
        match = re.match(r"cpu: (\d+)", block)
        if match and re.search(r"(?m)^\s*\.hres_active\s*:\s*1$", block):
            high.add(int(match[1]))
        match = re.search(r"(?m)^Per CPU device: (\d+)$", block)
        if (
            match
            and re.match(r"Tick Device: mode:\s+1\n", block)
            and re.search(r"(?m)^Clock Event Device: lapic(-deadline)?$", block)
            and re.search(r"(?m)^\s*event_handler:\s+hrtimer_interrupt$", block)
        ):
            local.add(int(match[1]))
    bad = cpus - (high & local)
    if bad:
        raise RuntimeError(
            f"high resolution local APIC with hrtimer_interrupt required on CPUs {sorted(bad)}"
        )


class Timex(ctypes.Structure):
    # Linux x86_64 adjtimex ABI, including the unused output fields.
    _fields_ = [
        ("modes", ctypes.c_uint),
        ("offset", ctypes.c_long),
        ("freq", ctypes.c_long),
        ("maxerror", ctypes.c_long),
        ("esterror", ctypes.c_long),
        ("status", ctypes.c_int),
        ("constant", ctypes.c_long),
        ("precision", ctypes.c_long),
        ("tolerance", ctypes.c_long),
        ("time", ctypes.c_long * 2),
        ("tick", ctypes.c_long),
        ("remaining", ctypes.c_byte * 128),
    ]


def check_cmdline() -> None:
    for word in Path("/proc/cmdline").read_text().replace('"', "").split():
        key, _, value = word.partition("=")
        if key.replace("-", "_") == "ntp_tick_adj" and not re.fullmatch(
            r"[+-]?(?:0[xX])?0+", value
        ):
            raise RuntimeError(f"--virtual-clock conflicts with {word}")


def check_rate() -> None:
    tx = Timex()
    if ctypes.CDLL(None, use_errno=True).adjtimex(ctypes.byref(tx)) < 0:
        raise OSError(ctypes.get_errno(), "adjtimex")
    tick = 1_000_000 // os.sysconf("SC_CLK_TCK")
    if tx.freq or tx.tick != tick:
        raise RuntimeError(
            f"--virtual-clock needs adjtimex freq=0 tick={tick}, got freq={tx.freq} tick={tx.tick}"
        )


def sync_units() -> dict[str, dict[str, bool]]:
    result = {}
    units = command(
        "systemctl", "list-unit-files", "--no-legend", "--type=service"
    )
    for line in units.splitlines():
        unit, state, *_ = line.split()
        if unit.removesuffix(".service") not in SERVICES or state == "alias":
            continue
        active = command(
            "systemctl", "show", "-p", "ActiveState", "--value", unit
        )
        result[unit] = {
            "active": active not in ("inactive", "failed"),
            "masked": state.startswith("masked"),
        }
    return result


def check_sync(units: dict[str, dict[str, bool]]) -> None:
    for unit, state in units.items():
        if state["active"] and state["masked"]:
            raise RuntimeError(
                f"{unit} is active and masked, cannot restart it"
            )


def suspend_sync() -> None:
    units = sync_units()
    check_sync(units)
    for unit, state in units.items():
        if not state["masked"]:
            command("systemctl", "mask", "--runtime", unit)
        command("systemctl", "stop", unit)
    for unit, state in sync_units().items():
        if state["active"] or not state["masked"]:
            raise RuntimeError(f"could not suspend {unit}")


def wait_sync_jobs(saved: dict[str, dict[str, bool]]) -> None:
    # The manager can still be running a job after systemctl died.
    end = time.monotonic() + 30
    while saved:
        jobs = command(
            "systemctl", "list-jobs", "--no-legend", "--plain", "--no-pager"
        )
        if not any(
            set(line.split()) & saved.keys() for line in jobs.splitlines()
        ):
            return
        if time.monotonic() >= end:
            raise RuntimeError("time sync jobs still pending")
        time.sleep(0.1)


def restore_sync(saved: dict[str, dict[str, bool]]) -> None:
    wait_sync_jobs(saved)
    current = sync_units()
    for unit, state in saved.items():
        if not state["masked"] and current[unit]["masked"]:
            command("systemctl", "unmask", "--runtime", unit)
        if state["active"] and not current[unit]["active"]:
            command("systemctl", "start", unit)
    wait_sync_jobs(saved)
    restored = sync_units()
    for unit, state in saved.items():
        if restored.get(unit) != state:
            raise RuntimeError(f"could not restore {unit}")


def external_tcp() -> bool:
    for path in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            _, local, peer, state, *_ = line.split()
            if state in ("06", "07", "0A"):  # TIME_WAIT, CLOSE, LISTEN
                continue
            if local.split(":")[0] != peer.split(":")[0]:
                return True
    return False


def renew() -> None:
    seq = (PARAMS / "packets").read_text()
    if external_tcp() or (PARAMS / "packets").read_text() != seq:
        seq = "0"
    (PARAMS / "grant").write_text(seq)


def select(name: str) -> None:
    SOURCE.write_text(name)
    if SOURCE.read_text().strip() != name:
        raise RuntimeError(f"could not select clocksource {name}")


def save(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data) + "\n")
    tmp.replace(path)


def initial_state() -> dict[str, Any]:
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {
        "sync": sync_units(),
        "keepalive": {k: (IPV4 / k).read_text() for k in KEEPALIVE},
        "target_ns": time.time_ns() - time.monotonic_ns(),
        "wall_ahead_ns": 0,
    }


def lustre_live() -> bool:
    if Path("/sys/module/ptlrpc").exists():
        return True
    return any(
        line.split(" - ", 1)[1].split()[0] in ("lustre", "lustre_tgt")
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
    )


def cleanup(
    directory: Path | None = None,
    *,
    defer_wall: bool = False,
    keep_active: bool = False,
) -> None:
    state = initial_state()
    if PARAMS.is_dir():
        (PARAMS / "grant").write_text("0")
    if SOURCE.read_text().strip() == "ltvm":
        select("kvm-clock")
    if SOURCE.read_text().strip() != "kvm-clock":
        raise RuntimeError("--virtual-clock requires kvm-clock")
    stats: dict[str, Any] = {}
    if PARAMS.is_dir():
        stats["skipped_ns"] = int((PARAMS / "skipped_ns").read_text())
        if directory:
            for key in ("jumps", "longest_ns", "vetoes", "nudges"):
                stats[key] = int((PARAMS / key).read_text())
            stats["overflow"] = (PARAMS / "overflow").read_text().strip() == "Y"
        # Commit the target before unloading or stepping. A retry after
        # either operation must not subtract the same skips twice.
        if not state.get("accounted"):
            state["target_ns"] -= stats["skipped_ns"]
            state["wall_ahead_ns"] += stats["skipped_ns"]
            state["accounted"] = True
            save(STATE, state)
        command("rmmod", "ltvm_clock")
        if PARAMS.is_dir():
            raise RuntimeError("ltvm_clock is still loaded")
    for key, value in state["keepalive"].items():
        path = IPV4 / key
        if path.read_text() != value:
            path.write_text(value)
        if path.read_text() != value:
            raise RuntimeError(f"could not restore {key}")
    if not defer_wall and not lustre_live():
        if state["wall_ahead_ns"]:
            target = state["target_ns"]
            time.clock_settime_ns(
                time.CLOCK_REALTIME, time.monotonic_ns() + target
            )
            if abs(time.time_ns() - time.monotonic_ns() - target) > 10_000_000:
                raise RuntimeError("could not restore guest wall time")
            state["wall_ahead_ns"] = 0
            save(STATE, state)
        restore_sync(state["sync"])
        STATE.unlink(missing_ok=True)
        if not keep_active:
            clear_active_if_safe()
    if directory and not stats and (directory / "virtual-clock.json").exists():
        stats = json.loads((directory / "virtual-clock.json").read_text())
    if directory and stats:
        stats.update(
            run_id=directory.name,
            enabled=True,
            wall_ahead_ns=state["wall_ahead_ns"],
        )
        save(directory / "virtual-clock.json", stats)


def clear_active_if_safe() -> None:
    if not STATE.exists() and not PARAMS.is_dir():
        ACTIVE.unlink(missing_ok=True)


def reset_clock(*, keep_active: bool = False) -> None:
    try:
        if STATE.exists() or PARAMS.is_dir():
            cleanup(keep_active=keep_active)
        if SOURCE.read_text().strip() != "kvm-clock":
            raise RuntimeError("--virtual-clock requires kvm-clock")
    finally:
        if not keep_active:
            clear_active_if_safe()


def enable(directory: Path) -> None:
    check_cmdline()
    check_timers()
    state = initial_state()
    check_sync(state["sync"])
    state["accounted"] = False
    save(STATE, state)
    suspend_sync()
    check_rate()
    for key, previous in state["keepalive"].items():
        if int(previous) > 2:
            (IPV4 / key).write_text("2")
    try:
        command("insmod", str(directory / "ltvm_clock.ko"))
    except subprocess.CalledProcessError:
        if "ltvm_clock: kernel IBT is enabled" in command("dmesg"):
            raise RuntimeError(
                "--virtual-clock requires kernel IBT off, create the VM with --virtual-clock"
            ) from None
        raise
    os.sync()
    select("ltvm")
    save(
        directory / "virtual-clock.json",
        {"run_id": directory.name, "enabled": True},
    )


def terminate(child: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=5)
    # Descendants can ignore TERM even when the session leader exits.
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGKILL)
    child.wait()
    with suppress(ChildProcessError):
        while True:
            os.waitpid(-child.pid, 0)


def reap_orphans(child: subprocess.Popen[bytes] | None) -> None:
    """As subreaper, reap the zombies of orphaned descendants (daemons
    a test started and killed), so pgrep no longer sees them."""
    me = os.getpid()
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        pid = int(p.name)
        if child is not None and pid == child.pid:
            continue
        try:
            stat = (p / "stat").read_text()
        except OSError:
            continue
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) > 1 and fields[0] == "Z" and int(fields[1]) == me:
            with suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)


def supervise(directory: Path, argv: list[str]) -> int:
    interrupted = 0
    stop_clock = False

    def stop(sig: int, frame: object) -> None:
        nonlocal interrupted, stop_clock
        if sig == signal.SIGUSR1:
            stop_clock = True
        else:
            interrupted = sig

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGUSR1):
        signal.signal(sig, stop)

    reset_clock(keep_active=True)
    child = None
    finished = False
    deferred = False
    try:
        try:
            if not (directory / "clock-stop").exists() and not interrupted:
                enable(directory)
            (directory / "ltvm_clock.ko").unlink()
            if interrupted:
                return 128 + interrupted
            child = subprocess.Popen(
                argv, start_new_session=True, pass_fds=(LOCK_FD,)
            )
            while child.poll() is None and not interrupted and not stop_clock:
                if (directory / "clock-stop").exists():
                    break
                renew()
                reap_orphans(child)
                time.sleep(0.5)
        finally:
            if STATE.exists():
                deferred = child is not None and child.poll() is None
                cleanup(directory, defer_wall=deferred)
            (directory / "clock-stopped").touch()
        while child.poll() is None and not interrupted:
            reap_orphans(child)
            time.sleep(0.2)
        finished = not interrupted
    finally:
        if child is not None and not finished:
            terminate(child)
        clear_active_if_safe()
    rc = child.wait()
    if deferred:
        cleanup(directory)
    return 128 - rc if rc < 0 else rc


if __name__ == "__main__":
    if sys.argv[1] == "--reset":
        reset_clock(keep_active="--keep-active" in sys.argv[2:])
        sys.exit(0)
    root = Path(sys.argv[1]).parent
    rc = 125
    try:
        # PR_SET_CHILD_SUBREAPER lets terminate reap orphaned group members.
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "prctl")
        rc = supervise(root, sys.argv[2:])
    except Exception:
        traceback.print_exc()
    clear_active_if_safe()
    (root / "done").write_text(f"rc={rc}\n")
    sys.exit(rc)
