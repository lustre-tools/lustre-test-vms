# SPDX-License-Identifier: BSD-3-Clause
"""Run inside the guest. The host may have disconnected before we start."""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import socket
import struct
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
PARAMS = Path("/sys/module/ltvm_timewarp/parameters")
IPV4 = Path("/proc/sys/net/ipv4")
STATE = Path("/run/ltvm-timewarp.json")
ACTIVE = Path("/run/ltvm-timewarp.active")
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


BASE_CLOCKS = {
    "kvm-clock": r"lapic(-deadline)?",
    "hyperv_clocksource_tsc_page": "Hyper-V clockevent",
    "arch_sys_counter": "arch_sys_timer",
}


def check_source() -> str:
    source = SOURCE.read_text().strip()
    if source == "tsc":
        select("kvm-clock")
        return "kvm-clock"
    if source not in BASE_CLOCKS:
        raise RuntimeError(
            f"--timewarp cannot use clocksource {source}; "
            "use kvm-clock, the Hyper-V reference TSC page or, on arm64, "
            "arch_sys_counter"
        )
    return source


def check_timers(source: str = "kvm-clock") -> None:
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
            raise RuntimeError("--timewarp cannot use broadcast timers")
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
            and re.search(
                rf"(?m)^Clock Event Device: {BASE_CLOCKS[source]}$", block
            )
            and re.search(r"(?m)^\s*event_handler:\s+hrtimer_interrupt$", block)
        ):
            local.add(int(match[1]))
    bad = cpus - (high & local)
    if bad:
        raise RuntimeError(
            f"high resolution local timer with hrtimer_interrupt required on CPUs {sorted(bad)}"
        )


ADJ_OFFSET = 0x0001
ADJ_FREQUENCY = 0x0002
ADJ_STATUS = 0x0010
ADJ_TICK = 0x4000
ADJ_OFFSET_SINGLESHOT = 0x8001
STA_PLL = 0x0001
STA_UNSYNC = 0x0040


class Timex(ctypes.Structure):
    # The 64-bit Linux adjtimex ABI, including the unused output fields.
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
            raise RuntimeError(f"--timewarp conflicts with {word}")


def adjtimex(**fields: int) -> Timex:
    tx = Timex()
    for name, value in fields.items():
        setattr(tx, name, value)
    if ctypes.CDLL(None, use_errno=True).adjtimex(ctypes.byref(tx)) < 0:
        raise OSError(ctypes.get_errno(), "adjtimex")
    return tx


def nominal_tick() -> int:
    return 1_000_000 // os.sysconf("SC_CLK_TCK")


def reset_rate() -> None:
    """Drop the correction a stopped time service left in the kernel."""
    # The kernel takes a new offset only while STA_PLL is set.
    adjtimex(
        modes=ADJ_OFFSET | ADJ_FREQUENCY | ADJ_STATUS | ADJ_TICK,
        status=STA_PLL,
        tick=nominal_tick(),
    )
    # Clears a pending leap second. STA_UNSYNC also keeps the kernel from
    # copying the skipped wall time to the RTC.
    adjtimex(modes=ADJ_STATUS, status=STA_UNSYNC)
    adjtimex(modes=ADJ_OFFSET_SINGLESHOT)


def check_rate() -> None:
    tx = adjtimex()
    tick = nominal_tick()
    if tx.freq or tx.tick != tick:
        raise RuntimeError(
            f"--timewarp needs adjtimex freq=0 tick={tick}, got freq={tx.freq} tick={tx.tick}"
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


def own_addresses() -> set[str]:
    """The guest's addresses, spelled as /proc/net/tcp and tcp6 do."""

    def words(packed: bytes) -> str:
        n = len(packed) // 4
        return "".join(f"{w:08X}" for w in struct.unpack(f"={n}I", packed))

    own = set()
    routes = Path("/proc/net/fib_trie")
    address = ""
    for line in routes.read_text().split("\n") if routes.exists() else ():
        line = line.strip()
        if line.startswith("|-- "):
            address = line[4:]
        elif line == "/32 host LOCAL":
            packed = socket.inet_aton(address)
            own.add(words(packed))
            own.add(words(bytes(10) + b"\xff\xff" + packed))
    addresses = Path("/proc/net/if_inet6")
    for line in addresses.read_text().split("\n") if addresses.exists() else ():
        if line:
            own.add(words(bytes.fromhex(line.split()[0])))
    return own


def external_tcp() -> bool:
    """Whether a TCP connection leaves the guest.  One between two of
    its own addresses does not, whichever NICs hold them: LNet with two
    interfaces connects to itself that way."""
    own: set[str] | None = None
    for path in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if not path.exists():
            continue
        for line in path.read_text().splitlines()[1:]:
            _, local, peer, state, *_ = line.split()
            if state in ("06", "07", "0A"):  # TIME_WAIT, CLOSE, LISTEN
                continue
            remote = peer.split(":")[0]
            if local.split(":")[0] == remote:
                continue
            if own is None:
                own = own_addresses()
            if remote not in own:
                return True
    return False


DEFAULT_BUDGET_S = 1800

# Test-framework progress in auster's output, anchored at line start.
PROGRESS = (
    (re.compile(r"Started at "), lambda m: "setup"),
    (re.compile(r"== (\S+) test (\S+?): "), lambda m: f"{m[1]} test {m[2]}"),
    (
        re.compile(r"(PASS|FAIL|SKIP) (\S+) \(\d+s\)"),
        lambda m: f"after test {m[2]}",
    ),
    (
        re.compile(r"== (\S+) test complete, duration "),
        lambda m: f"{m[1]} cleanup",
    ),
    (
        re.compile(r"=== (\S+): (start|finish) (setup|cleanup) "),
        lambda m: (
            f"{m[1]} {m[3]}" if m[2] == "start" else f"after {m[1]} {m[3]}"
        ),
    ),
    (re.compile(r"(\S+) returned -?\d+$"), lambda m: f"after {m[1]}"),
)


class Guard:
    """Limit the guest time skipped between test-framework progress lines.

    The module holds the ceiling, so a late check cannot overshoot it.
    Only new lines of the suite's output that the framework writes at a
    phase change reset it; other output does not.
    """

    def __init__(self, directory: Path, budget_s: int) -> None:
        self.out = directory / "out"
        self.budget_ns = budget_s * 1_000_000_000
        self.offset = 0
        self.partial = b""
        self.phase = "setup"
        self.longest_ns = 0
        self.longest_phase = ""
        self.test = ""
        self.tests: dict[str, int] = {}
        self.tripped: dict[str, Any] | None = None
        with suppress(OSError):
            self.offset = self.out.stat().st_size

    def arm(self) -> None:
        if self.budget_ns:
            (PARAMS / "budget").write_text(str(self.budget_ns))

    def used_ns(self) -> int:
        limit = int((PARAMS / "skip_limit_ns").read_text())
        skipped = int((PARAMS / "skipped_ns").read_text())
        return min(skipped - (limit - self.budget_ns), self.budget_ns)

    def note(self, used: int) -> None:
        if used > self.longest_ns:
            self.longest_ns = used
            self.longest_phase = self.phase

    def charge(self, used: int) -> None:
        """Close the current phase.  Its skips go to the subtest it is or
        follows; those of setup and cleanup are in no subtest."""
        if self.test:
            self.tests[self.test] = self.tests.get(self.test, 0) + used

    def lines(self) -> list[str]:
        try:
            with self.out.open("rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return []
        self.offset += len(data)
        *whole, self.partial = (self.partial + data).split(b"\n")
        return [line.decode("utf-8", "replace") for line in whole]

    def check(self) -> bool:
        """True once the current phase has used its whole budget."""
        if not self.budget_ns or self.tripped:
            return bool(self.tripped)
        progress = None
        test = self.test
        for line in self.lines():
            for pattern, name in PROGRESS:
                match = pattern.match(line.rstrip())
                if match:
                    progress = name(match)
                    if not progress.startswith("after test "):
                        test = progress if " test " in progress else ""
                    break
        if progress:
            used = self.used_ns()
            self.note(used)
            self.charge(used)
            self.phase = progress
            self.test = test
            self.arm()
            return False
        used = self.used_ns()
        self.note(used)
        if used < self.budget_ns:
            return False
        self.charge(used)
        self.tripped = {"phase": self.phase, "skipped_ns": used}
        return True

    def record(self) -> dict[str, Any]:
        if self.budget_ns and not self.tripped:
            with suppress(OSError, ValueError):
                used = self.used_ns()
                self.note(used)
                self.charge(used)
        return {
            "budget_ns": self.budget_ns,
            "longest_phase": self.longest_phase,
            "longest_phase_ns": self.longest_ns,
            "tripped": self.tripped,
            "tests": self.tests,
        }


def renew() -> None:
    seq = (PARAMS / "packets").read_text()
    if external_tcp():
        seq = "socket"
    elif (PARAMS / "packets").read_text() != seq:
        seq = "packet"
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
        "clocksource": check_source(),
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
    guard: dict[str, Any] | None = None,
) -> None:
    state = initial_state()
    if PARAMS.is_dir():
        (PARAMS / "grant").write_text("0")
    if SOURCE.read_text().strip() == "ltvm":
        select(state.get("clocksource", "kvm-clock"))
    check_source()
    stats: dict[str, Any] = {}
    if PARAMS.is_dir():
        stats["skipped_ns"] = int((PARAMS / "skipped_ns").read_text())
        if directory:
            for key in ("jumps", "longest_ns", "vetoes", "nudges"):
                stats[key] = int((PARAMS / key).read_text())
            stats["overflow"] = (PARAMS / "overflow").read_text().strip() == "Y"
            stats["packets"] = int((PARAMS / "packets").read_text())
            wall = (PARAMS / "wall_ns").read_text().splitlines()
            stats["wall_ns"] = {
                name: int(ns) for name, ns in map(str.split, wall)
            }
        # Commit the target before unloading or stepping. A retry after
        # either operation must not subtract the same skips twice.
        if not state.get("accounted"):
            state["target_ns"] -= stats["skipped_ns"]
            state["wall_ahead_ns"] += stats["skipped_ns"]
            state["accounted"] = True
            save(STATE, state)
        command("rmmod", "ltvm_timewarp")
        if PARAMS.is_dir():
            raise RuntimeError("ltvm_timewarp is still loaded")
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
    if directory and not stats and (directory / "timewarp.json").exists():
        stats = json.loads((directory / "timewarp.json").read_text())
    if directory and stats:
        stats.update(
            run_id=directory.name,
            enabled=True,
            wall_ahead_ns=state["wall_ahead_ns"],
        )
        if guard is not None:
            stats["guard"] = guard
        save(directory / "timewarp.json", stats)


def clear_active_if_safe() -> None:
    if not STATE.exists() and not PARAMS.is_dir():
        ACTIVE.unlink(missing_ok=True)


def reset_clock(*, keep_active: bool = False) -> None:
    try:
        if STATE.exists() or PARAMS.is_dir():
            cleanup(keep_active=keep_active)
        check_source()
    finally:
        if not keep_active:
            clear_active_if_safe()


def enable(directory: Path) -> None:
    check_cmdline()
    source = check_source()
    check_timers(source)
    state = initial_state()
    state["clocksource"] = source
    check_sync(state["sync"])
    state["accounted"] = False
    save(STATE, state)
    suspend_sync()
    reset_rate()
    check_rate()
    for key, previous in state["keepalive"].items():
        if int(previous) > 2:
            (IPV4 / key).write_text("2")
    try:
        command(
            "insmod",
            str(directory / "ltvm_timewarp.ko"),
            f"base_clock={source}",
        )
    except subprocess.CalledProcessError:
        if "ltvm_timewarp: kernel IBT is enabled" in command("dmesg"):
            raise RuntimeError(
                "--timewarp requires kernel IBT off, create the VM with --timewarp"
            ) from None
        raise
    os.sync()
    select("ltvm")
    save(
        directory / "timewarp.json",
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
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    while True:
        try:
            exited = os.waitid(os.P_ALL, 0, flags)
        except ChildProcessError:
            return
        if exited is None:
            return
        if (
            child is not None
            and child.returncode is None
            and exited.si_pid == child.pid
        ):
            child.poll()
        else:
            with suppress(ChildProcessError):
                os.waitpid(exited.si_pid, os.WNOHANG)


def supervise(
    directory: Path, argv: list[str], budget_s: int = DEFAULT_BUDGET_S
) -> int:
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
    guard = Guard(directory, budget_s)
    try:
        try:
            if not (directory / "clock-stop").exists() and not interrupted:
                enable(directory)
                guard.arm()
            (directory / "ltvm_timewarp.ko").unlink()
            if interrupted:
                return 128 + interrupted
            child = subprocess.Popen(
                argv, start_new_session=True, pass_fds=(LOCK_FD,)
            )
            while child.poll() is None and not interrupted and not stop_clock:
                if (directory / "clock-stop").exists():
                    break
                if guard.check():
                    print(
                        f"ltvm timewarp: {guard.phase} skipped its budget of "
                        f"{budget_s}s of guest time without progress; "
                        "continuing on ordinary time",
                        flush=True,
                    )
                    (directory / "clock-stop").touch()
                    break
                renew()
                reap_orphans(child)
                time.sleep(0.5)
        finally:
            if STATE.exists():
                deferred = child is not None and child.poll() is None
                cleanup(
                    directory,
                    defer_wall=deferred,
                    guard=guard.record() if PARAMS.is_dir() else None,
                )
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
    budget = DEFAULT_BUDGET_S
    if sys.argv[1] == "--budget":
        budget = int(sys.argv[2])
        del sys.argv[1:3]
    root = Path(sys.argv[1]).parent
    rc = 125
    try:
        # PR_SET_CHILD_SUBREAPER lets terminate reap orphaned group members.
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "prctl")
        rc = supervise(root, sys.argv[2:], budget)
    except Exception:
        traceback.print_exc()
    clear_active_if_safe()
    (root / "done").write_text(f"rc={rc}\n")
    sys.exit(rc)
