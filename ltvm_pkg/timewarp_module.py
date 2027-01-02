"""The clock that --timewarp puts into a guest: a kernel module.

timewarp.py is what the rest of ltvm asks; this is how it is done.  guest.py,
in the guest, switches to the module's clock, renews it while a command
runs, and takes it away again.  The module holds the clock while a TCP
connection leaves the VM, so a command does not run in the ssh that starts
it.  The guest says on its serial console that the command has ended, and
the host reads that in the console's log.

A command of ltvm and a suite's run.sh have the guest's side in common:
lock_lines() and reset_lines() before the clock, and PUT_RIGHT after it.
"""

from __future__ import annotations

import base64
import codecs
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from . import interrupts, remote_host, timewarp_nodes
from .processes import is_macos, is_running
from .suite_active import active_run_check
from .vm_net import run_ssh
from .vm_state import VMInfo, accel_for

if TYPE_CHECKING:
    from . import host_dump

# -- the guest's side ------------------------------------------------------

LOCK = "/run/ltvm-timewarp.lock"
ACTIVE = "/run/ltvm-timewarp.active"
# What guest.py has changed and has yet to put back.
STATE = "/run/ltvm-timewarp.json"
# The clock was on since the guest booted, so it can be.
WORKED = "/run/ltvm-timewarp.worked"
# The guest.py of the last command, and the directories of the commands.
KEPT = "/run/ltvm-timewarp.py"
COMMANDS = "/root/ltvm-timewarp"

_PYTHON = """\
timewarp_python=
for candidate in python3 python3.11; do
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
    timewarp_python="$candidate"
    break
  fi
done"""


def _python_lines(d: str) -> list[str]:
    return [
        *_PYTHON.splitlines(),
        "[[ -n $timewarp_python ]] || { "
        "echo 'timewarp needs Python 3.9 or newer in the guest' >&2; "
        f"echo rc=125 > {d}/done; exit 125; }}",
    ]


def lock_lines(d: str) -> list[str]:
    """The lines of *d*/run.sh that take the guest's clock for it, or end
    it with status 125."""
    return [*_python_lines(d), *_take_lines(d)]


def _take_lines(d: str) -> list[str]:
    return [
        f"exec 9>{LOCK}",
        "flock -n 9 || { echo 'another timewarp run is active' >&2; "
        f"echo rc=125 > {d}/done; exit 125; }}",
        f"touch {ACTIVE}",
    ]


def reset_lines(d: str, prepare: list[str]) -> list[str]:
    """The lines after lock_lines() that put right what an earlier command
    left of its clock, and then run *prepare*, all of it or nothing."""
    return [
        "(",
        "set -e",
        f'"$timewarp_python" {d}/guest.py --reset --keep-active',
        *prepare,
        ")",
        f'(( $? == 0 )) || {{ "$timewarp_python" {d}/guest.py --reset; '
        f"echo rc=125 > {d}/done; exit 125; }}",
    ]


# Ends with 125 while a command or a suite has the clock on.  One that has
# ended may have left the date ahead, which stops nobody.
NOT_ON = f"""\
if [[ -e {LOCK} ]] && ! flock -n {LOCK} true; then
    echo 'a command or a suite is running on this VM with timewarp: wait until it ends' >&2
    exit 125
fi
"""

_AHEAD = f"""\
ltvm_ahead=$(grep -o '"wall_ahead_ns": [0-9]*' {STATE} 2>/dev/null)
ltvm_ahead=$((${{ltvm_ahead##* }} / 1000000000))"""

# Says how many seconds the guest's date is ahead, for ahead().
AHEAD = f"""\
if [[ -e {STATE} ]]; then
    {_AHEAD}
    (( ltvm_ahead == 0 )) || echo "ltvm-ahead $ltvm_ahead"
fi
"""

# For after an unmount.  An earlier command with --timewarp leaves the
# guest's date ahead and its time services stopped while Lustre is loaded,
# as Lustre compares its deadlines with the date.  This puts both right once
# it is not.  It does nothing where there is nothing to put right, and never
# fails.  A released ltvm kept no copy of guest.py but the suite's own.
PUT_RIGHT = f"""\
if [[ -e {STATE} ]]; then (
    exec 9>{LOCK} && flock -n 9 || exit 0
    {_AHEAD}
    {_PYTHON.replace(chr(10), chr(10) + "    ")}
    for kept in {KEPT} $(ls -t /root/ltvm-suite/*/guest.py 2>/dev/null); do
        [[ -e $kept ]] || continue
        "$timewarp_python" "$kept" --reset ||
            echo "warning: cannot put the guest's clock right" >&2
        break
    done
    [[ -e {STATE} ]] || (( ltvm_ahead == 0 )) ||
        printf "note: the guest's date was %ss ahead since a command with %s\\n" \\
            "$ltvm_ahead" "timewarp, and is right again" >&2
) 9>&- || :; fi
"""


# -- the module ------------------------------------------------------------

SRC = Path(__file__).resolve().parents[1] / "timewarp"
FILES = ("Kbuild", "ltvm_timewarp.c")


# What tickless_args() adds, or did in an earlier ltvm.
ADDED = ("nohz=on", "ibt=off", "no-kvmapf")


def tickless_args(args: str) -> str:
    """The kernel arguments *args* of a new VM with those the clock needs.
    Raises ValueError where *args* say otherwise."""
    for word in args.replace('"', "").split():
        key, _, value = word.partition("=")
        if key.replace("-", "_") == "ntp_tick_adj" and not re.fullmatch(
            r"[+-]?(?:0[xX])?0+", value
        ):
            raise ValueError(f"--timewarp conflicts with --kernel-args {word}")
    # A time warp guest has the host's arch, and only x86_64 has IBT.
    arm = is_macos() or platform.machine() == "aarch64"
    for required in ("nohz=on", *(() if arm else ("ibt=off",))):
        key = required.split("=")[0] + "="
        modes = [arg for arg in args.split() if arg.startswith(key)]
        if modes and modes[-1] != required:
            raise ValueError(
                f"--timewarp conflicts with --kernel-args {modes[-1]}"
            )
        if not modes:
            args = f"{args} {required}".strip()
    return args


def by_default() -> bool:
    """Whether create makes the VMs of this host capable unasked.  A host
    set to a periodic tick has chosen against it."""
    from .qemu_run import periodic_tick

    return not periodic_tick()


def default_args(args: str, target: str, arch: str) -> str:
    """tickless_args() for a VM whose create was not asked for it: *args* as
    they are where it cannot work, or they or the host's tick say no."""
    try:
        check_platform(target, arch)
        ours = tickless_args(args)
    except (RuntimeError, ValueError):
        return args
    return ours if accel_for(arch) != "tcg" and by_default() else args


def same_args(asked: str, has: str) -> bool:
    """Whether *has*, of a VM, is what a create with *asked* gave it, which
    may have added the clock's."""
    words = asked.split()
    return words == [
        word for word in has.split() if word in words or word not in ADDED
    ]


def capable(vm: VMInfo) -> bool:
    """Whether *vm* boots with what tickless_args() adds: its clock can then
    make long jumps, and the module loads."""
    modes = dict(a.split("=", 1) for a in vm.kernel_args.split() if "=" in a)
    return modes.get("nohz") == "on" and (
        vm.arch != "x86_64" or modes.get("ibt") == "off"
    )


X86_TARGETS = (
    "rocky8",
    "rocky9",
    "rocky10",
    "debian13",
    "mainline",
    "ubuntu2604-server",
)
# aarch64 guests, under KVM or on an Apple silicon Mac under HVF.
ARM_TARGETS = ("rocky9", "rocky10")


def check_platform(target: str, arch: str) -> None:
    if is_macos():
        if target not in ARM_TARGETS or accel_for(arch) != "hvf":
            raise RuntimeError(
                "--timewarp on macOS requires an aarch64 Rocky 9/10 guest "
                "on Apple silicon"
            )
        return
    targets = {"x86_64": X86_TARGETS, "aarch64": ARM_TARGETS}
    if (
        target not in targets.get(arch, ())
        or platform.machine() != arch
        or platform.system() != "Linux"
    ):
        raise RuntimeError(
            "--timewarp requires an x86_64 Rocky 8/9/10, Debian 13, "
            "mainline or Ubuntu 26.04 server KVM guest, or an aarch64 "
            "Rocky 9/10 one"
        )


def check(vm: VMInfo) -> None:
    """Raise RuntimeError where the clock does not work."""
    check_platform(vm.os_id, vm.arch)
    if vm.ost_pi:
        raise RuntimeError("--timewarp cannot be used on NVMe PI shapes")


def build(vm: VMInfo) -> Path:
    from . import (
        build_timeout,
        kernel_fit,
        kernel_store,
        module_build,
        release_package,
    )
    from .artifact_lock import build_lock
    from .cli.build import _podman_machine_autostop
    from .host_setup import check_podman_machine_macos
    from .paths import user_cache_root
    from .target_config import TargetConfig

    kernel = Path(vm.kernel)
    tree = kernel.parent / "build-tree"
    current = kernel_store.current_kernel(kernel.parent)
    if (
        not current
        or not kernel.is_file()
        or not kernel_store._same_file(kernel.stat(), current.stat())
    ):
        raise RuntimeError(
            "--timewarp needs the current kernel's matching build tree"
        )
    release = tree / "include/config/kernel.release"
    if not release.is_file() or release.read_text().strip() != vm.kver:
        raise RuntimeError(
            f"--timewarp needs a build tree for {vm.kver} at {tree}"
        )
    # The name says which build of the kernel the module is for, so a
    # module that is there fits, and stays what a reader found.
    digest = hashlib.sha256()
    for path in (SRC / f for f in FILES):
        digest.update(path.read_bytes())
    identity = {
        "stripped": True,
        "kernel": vm.kver,
        **kernel_fit.contents(kernel.parent),
        **kernel_fit.generation(kernel.parent),
    }
    digest.update(json.dumps(identity, sort_keys=True).encode())
    out = user_cache_root() / "timewarp" / digest.hexdigest()
    ko = out / "ltvm_timewarp.ko"
    with build_lock(out):
        if not ko.is_file():
            target = TargetConfig(vm.os_id, arch=vm.arch or None)
            tag = target.container_tag
            check_podman_machine_macos()
            if not release_package.container_image_id(tag) and not (
                release_package.load_saved_container(target)
            ):
                raise RuntimeError(
                    f"--timewarp needs build container {tag}; "
                    f"run ltvm build container {vm.os_id}"
                )
            out.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=out) as tmp:
                for name in FILES:
                    shutil.copyfile(SRC / name, Path(tmp) / name)
                # It takes a slot and does not wait for one.  The caller
                # holds the VM's deploy lock and has the guest ready to
                # start the suite, and a place behind Lustre builds can
                # take many minutes.  Going over the budget costs one
                # compiler process for a few seconds.
                with _podman_machine_autostop() as machine:
                    why = module_build.run(
                        "timewarp",
                        vm.kver,
                        tag,
                        # Nearly all of it is debug information, which
                        # every command would send to the guest.
                        "make -C /kbuild M=/src modules && "
                        f"strip --strip-debug /src/{ko.name}",
                        [f"{tree}:/kbuild:ro", f"{tmp}:/src"],
                        limit=build_timeout.TIMEWARP,
                        wait=False,
                    ).why
                    machine.success = not why
                if why:
                    raise RuntimeError(f"ltvm_timewarp build failed: {why}")
                (Path(tmp) / ko.name).replace(ko)
    return ko


def payload(vm: VMInfo, script: str) -> str:
    """The module, guest.py and *script* as run.sh, for the standard input
    of an ssh that unpacks them."""
    import tarfile

    from . import artifact_lock

    try:
        with artifact_lock.using(Path(vm.kernel)):
            module = build(vm)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=1) as archive:
            archive.add(module, arcname=module.name)
            archive.add(SRC / "guest.py", arcname="guest.py")
            info = tarfile.TarInfo("run.sh")
            data = script.encode()
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        return base64.b64encode(buf.getvalue()).decode()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"could not prepare --timewarp: {e}") from e


def unpack(d: str) -> str:
    """Shell that puts a payload() from its standard input into *d*."""
    return f"base64 -d | tar -xz -C {d}"


# -- a command -------------------------------------------------------------

# Bytes of each stream that one look fetches.
CHUNK = 4 << 20
# Seconds until each look at the guest, the last one again and again.  Each
# is an ssh, which holds the clock for as long as it is open: one every 3 s
# did not slow recovery-small 138.  Where the guest's console tells of the
# end, a look is only for the output.
LOOKS = (1, 2, 3)
RARE_LOOKS = (5, 10, 15)
# Seconds without an answer after which the guest is given up, as long as
# ssh itself takes to notice, and a busy guest to log in.
LOST = 60
# How much longer than the host the guest lets a command run.
GRACE = 60
# Seconds that a command has to end before the guest turns to the clock.
AT_ONCE = 0.2


class NotOn(RuntimeError):
    """The guest's clock could not be put on, and the command did not run."""


class _Stream:
    """What the command wrote to one of its streams, and where it goes."""

    def __init__(self, sink: IO[str] | None) -> None:
        self.sink = sink
        self.size = 0
        self.text = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def add(self, data: bytes, last: bool = False) -> None:
        self.size += len(data)
        if raw := getattr(self.sink, "buffer", None):
            # As ssh would pass it on, text or not.
            raw.write(data)
            raw.flush()
            return
        text = self._decoder.decode(data, last)
        if self.sink is None:
            self.text += text
        elif text:
            self.sink.write(text)
            self.sink.flush()


class _Job:
    """One command in the guest."""

    def __init__(
        self,
        vm: VMInfo,
        command: str,
        budget: int,
        timeout: float,
        stream: IO[str] | None,
    ) -> None:
        self.vm = vm
        self.id = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        self.dir = f"{COMMANDS}/{self.id}"
        self.out = _Stream(stream)
        self.err = _Stream(None if stream is None else sys.stderr)
        self.began = False
        self.rc: int | None = None
        self.stats: dict[str, Any] = {}
        self.command = command
        self.budget = budget
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.answered = time.monotonic()
        self.console: host_dump.Console | None = None
        if not remote_host.host_of(vm):
            with contextlib.suppress(OSError):
                size = vm.log_path.stat().st_size
                if os.access(vm.log_path, os.R_OK):
                    from . import host_dump

                    self.console = host_dump.Console(vm.log_path, size)

    # Shell.

    def _run_script(self) -> str:
        """Once the clock has worked in this guest, the command starts
        before it is on, and guest.py is for one that takes longer: a short
        one would wait for the clock and have nothing to skip.

        Not so where guest.py has something to put right first, as the
        date once Lustre is unloaded.  Nor the first time, as whoever asks
        for a clock that the guest cannot have gets an error instead of the
        command."""
        d = self.dir
        command = f"bash -c {shlex.quote(self.command)}"
        return "\n".join(
            [
                "#!/bin/bash",
                f"exec > {d}/out 2> {d}/err",
                f"echo $$ > {d}/pid",
                "find_python() {",
                *_python_lines(d),
                "}",
                "at_once= started=",
                f"if [[ -e {WORKED} && ! -d /sys/module/ltvm_timewarp ]] &&",
                f"    [[ ! -e {STATE} || -d /sys/module/ptlrpc ]]; then",
                "    at_once=1",
                "else",
                "    find_python",
                "fi",
                *_take_lines(d),
                "if [[ $at_once ]]; then",
                *self._at_once_lines(command),
                "fi",
                # Those whose end the host has seen, or a day old.
                f"for old in {COMMANDS}/*/; do",
                f"    [[ $old == {d}/ ]] && continue",
                "    [[ -e $old/seen || $(find $old -maxdepth 0 -mmin +1440) ]]"
                " && rm -rf $old",
                "done",
                "if [[ $at_once ]]; then",
                *self._short_lines(),
                "    find_python",
                "fi",
                f'exec "$timewarp_python" {d}/guest.py --budget {self.budget} '
                f"--limit {int(self.timeout) + GRACE} $started {d}/run.sh "
                f"{command}",
                "",
            ]
        )

    def _at_once_lines(self, command: str) -> list[str]:
        """Start the command, as a job of its own process group.  The shell
        around it keeps the status for whoever waits: this script, or
        guest.py in its place."""
        d = self.dir
        return [
            f"mkfifo {d}/end",
            f"exec 7<> {d}/end",
            "stopped=",
            "trap stopped=1 TERM",
            "set -m",
            "(",
            # A signal to the whole group is for the command, which may do
            # something about it.  This shell waits for it, and then goes on.
            "trap : HUP INT TERM",
            f"{command} 2>&8 7>&- 8>&-",
            "rc=$?",
            f"echo $rc > {d}/rc",
            "echo $rc >&7",
            # Without what bash has to say of a command that was killed.
            ") 8>&2 2> /dev/null &",
            "job=$!",
            "set +m",
            f": > {d}/began",
        ]

    def _short_lines(self) -> list[str]:
        """End here if the command has ended by now."""
        d = self.dir
        return [
            "rc=",
            f"read -r -t {AT_ONCE} -u 7 rc",
            # The shell around it is gone as well, if it killed its group.
            "if [[ ! $rc ]] && ! kill -0 $job; then",
            "    wait $job",
            "    rc=$?",
            "fi 2> /dev/null",
            "if [[ $stopped ]]; then",
            "    kill -TERM -- -$job",
            "    read -r -t 5 -u 7 rc",
            "    kill -KILL -- -$job",
            f"    rc={128 + signal.SIGTERM}",
            "fi 2> /dev/null",
            "if [[ $rc ]]; then",
            "    ahead=0",
            f"    if [[ -e {STATE} && -d /sys/module/ptlrpc ]]; then",
            f"        ahead=$(grep -o '\"wall_ahead_ns\": [0-9]*' {STATE})",
            f"    elif [[ -e {STATE} ]]; then",
            # It has unloaded Lustre.
            "        find_python",
            f'        "$timewarp_python" {d}/guest.py --reset',
            "    fi",
            f"    [[ -e {STATE} ]] || rm -f {ACTIVE}",
            # Something it left running may have the file open.
            "    flock -u 9",
            '    echo "{\\"skipped_ns\\": 0,'
            ' \\"wall_ahead_ns\\": ${ahead##* }}"'
            f" > {d}/timewarp.json",
            f"    echo rc=$rc > {d}/done",
            "    exit",
            "fi",
            # guest.py takes this signal, once it is there.
            "trap '' TERM",
            "exec 7>&-",
            'started="--started $job"',
            f": > {d}/late",
        ]

    def _look_script(self) -> str:
        """Prints what there is to know.  The state first: what the command
        wrote is whole once it is done."""
        return f"""\
cd {self.dir} 2>/dev/null || {{ echo 'state gone'; exit 0; }}
if [[ ! -s done ]] && ! grep -aqsF {self.dir} "/proc/$(<pid)/cmdline"; then
    [[ -s done ]] || echo 'state gone'
fi
[[ -s done ]] && ended="$(<done)"
[[ -e began ]] && echo 'state began'
look() {{
    (( $(stat -c %s "$1" 2>/dev/null || echo 0) > $2 + {CHUNK} )) && echo 'state more'
    echo "$1 $(tail -c +$(($2 + 1)) "$1" 2>/dev/null | head -c {CHUNK} | base64 -w0)"
}}
look out {self.out.size}
look err {self.err.size}
if [[ $ended ]]; then
    echo "stats $(cat timewarp.json 2>/dev/null)"
    echo "$ended"
    touch seen
fi
true
"""

    def _start_script(self) -> str:
        d = self.dir
        return f"""\
{active_run_check()}
{timewarp_nodes.CONNECTIONS}
mkdir -p {d} && {unpack(d)} || exit 1
keyring=$(type -P keyctl) && keyring+=" session -"
# The shell ignores both in what it starts with "&", for good.
(
    trap - INT QUIT
    exec setsid $keyring bash {d}/run.sh > /dev/null 2>&1 < /dev/null
) &
# A short command ends meanwhile, and needs no other ssh.  The pipe is to wait
# on: sleep would be a process each time.
exec 6<> <(:)
for ((i = left = 0; i < 500 && left < 8; i++)); do
    [[ -e {d}/done || -e {d}/late ]] && break
    [[ -e {d}/began && ! -p {d}/end ]] && ((left++))
    read -r -t 0.01 -u 6
done
{self._look_script()}"""

    # The host's side.

    def _read(self, said: str) -> bool:
        """Take in what a look printed.  Whether there is more to fetch."""
        self.answered = time.monotonic()
        words = [line.partition(" ") for line in said.splitlines()]
        state = {rest for key, _, rest in words if key == "state"}
        self.began |= "began" in state
        ended = next((k for k, _, _ in words if k.startswith("rc=")), None)
        more = "more" in state
        for key, _, rest in words:
            if key in ("out", "err"):
                stream = self.out if key == "out" else self.err
                if not self.began and not ended:
                    continue
                if not self.began:
                    # Why it did not.
                    self.err.sink = None
                stream.add(base64.b64decode(rest), bool(ended) and not more)
            elif key == "stats" and rest:
                with contextlib.suppress(ValueError):
                    self.stats = json.loads(rest)
        if ended and not more:
            self.rc = int(ended[3:])
        elif "gone" in state and not ended:
            # The guest was restarted, or something killed guest.py.
            self.rc = 255
        return more

    def look(
        self, script: str, timeout: float, stdin: str | None = None
    ) -> bool:
        """Run a script that ends with _look_script().  False if the guest
        did not answer."""
        more = True
        while more:
            r = run_ssh(
                self.vm.ssh_host,
                script,
                timeout=timeout,
                stdin=stdin,
                retry_connect=stdin is not None,
            )
            if r.returncode:
                self.trouble = r
                return False
            if stdin is not None and (
                warning := timewarp_nodes.other_machines(self.vm.name, r.stdout)
            ):
                print(warning, file=sys.stderr)
            stdin = None
            more = self._read(r.stdout)
            script = self._look_script()
        return True

    def start(self) -> None:
        stdin = payload(self.vm, self._run_script())
        timeout = max(1, min(60, self.deadline - time.monotonic()))
        if self.look(self._start_script(), timeout, stdin):
            return
        r = self.trouble
        if r.returncode == 255:
            # As run_ssh() has it, for whoever explains that.
            self.rc = 255
            self.err.add((r.stderr or "").encode())
            return
        raise NotOn((r.stderr or "").strip() or f"rc={r.returncode}")

    def _down(self) -> bool:
        if self.console is None:
            return False
        from . import host_dump

        return host_dump.PANIC_MARKER in self.console.tail or not is_running(
            self.vm
        )

    def follow(self, check: Callable[[], None] | None) -> None:
        """Wait for the command to end."""
        wanted = self.out.sink is not None or self.console is None
        looks = list(LOOKS if wanted else RARE_LOOKS)
        end = f"ltvm: timewarp {self.id} ended".encode()
        due = time.monotonic() + looks[0]
        checked = 0.0
        while self.rc is None:
            now = time.monotonic()
            if now >= self.deadline:
                raise subprocess.TimeoutExpired(self.command, self.timeout)
            ended = False
            if self.console is not None:
                self.console.read()
                ended = end in self.console.tail
            if now >= checked + 1:
                checked = now
                if check:
                    check()
                if self._down():
                    self.rc = 255
                    return
            if ended or now >= due:
                left = max(1, min(20, self.deadline - now))
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.look(self._look_script(), left)
                if len(looks) > 1:
                    looks.pop(0)
                due = time.monotonic() + looks[0]
                if self.answered < time.monotonic() - LOST:
                    self.rc = 255
                continue
            time.sleep(0.05)

    def stop(self) -> None:
        """End the command in the guest, which nobody waits for now."""
        if self.rc is not None or self._down():
            return
        kill = f"""\
if pid=$(cat {self.dir}/pid 2>/dev/null) && grep -aqsF {self.dir} "/proc/$pid/cmdline"; then
    for ((i = 0; i < 150; i++)); do
        [[ -e {self.dir}/done || ! -e /proc/$pid ]] && break
        # Again, as it does not listen while it starts guest.py.
        ((i % 10)) || kill -TERM "$pid"
        sleep 0.1
    done
fi
"""
        try:
            stopped = self.look(kill + self._look_script(), 30)
        except (OSError, subprocess.SubprocessError):
            stopped = False
        if not stopped or self.rc is None:
            print(
                f"warning: could not stop the command on {self.vm.name}; it "
                f"ends {int(self.timeout) + GRACE}s after its start at the "
                "latest",
                file=sys.stderr,
            )


@dataclass
class Ran:
    """A command that ended, and what the clock did meanwhile."""

    result: subprocess.CompletedProcess[str]
    skipped: float = 0.0
    # Seconds that the guest's date is ahead now.
    ahead: float = 0.0
    # The budget did.
    ran_out: bool = False
    # False if the guest did not say.
    known: bool = True


def run(
    vm: VMInfo,
    command: str,
    budget: int,
    timeout: float,
    stream: IO[str] | None,
    check: Callable[[], None] | None,
) -> Ran:
    """Timewarp.run() for one command."""
    job = _Job(vm, command, budget, timeout, stream)
    with interrupts.handled():
        try:
            job.start()
            job.follow(check)
        except BaseException:
            job.stop()
            raise
    if not job.began and job.rc == 125:
        # Of a traceback, the error.
        why = job.err.text.strip().rpartition("\n")[2]
        raise NotOn(why.removeprefix("RuntimeError: "))
    ran = Ran(
        subprocess.CompletedProcess(
            command, job.rc or 0, job.out.text, job.err.text
        )
    )
    if job.began:
        try:
            ran.skipped = job.stats["skipped_ns"] / 1e9
            ran.ahead = job.stats["wall_ahead_ns"] / 1e9
            guard = job.stats.get("guard") or {}
            ran.ran_out = bool(guard.get("tripped"))
        except KeyError:
            ran.known = False
    return ran


# -- a suite ---------------------------------------------------------------

# The suite's command in its run.sh begins with this.
RUN_LINE = re.compile(
    r'^exec (?:python3|"\$timewarp_python") \S+/guest\.py '
    r"(?:--budget \d+ )?\S+/run\.sh env "
)


def run_line(d: str, budget: int, command: str) -> str:
    """The end of *d*/run.sh, after lock_lines() and reset_lines(): run
    *command*, with its environment before it, with the clock on."""
    return (
        f'exec "$timewarp_python" {d}/guest.py --budget {budget} '
        f"{d}/run.sh env {command}"
    )


def stop_script(d: str) -> str:
    """Shell that returns a suite to ordinary time, and waits for its
    counters.  If it is there before the launch, mkdir in
    suite_run.launch_command() must fail."""
    return (
        f"mkdir -p {d} && cd {d} && touch clock-stop || exit 1\n"
        "[[ -e started || -e run.sh ]] || exit 0\n"
        "for ((i=0; i<100; i++)); do\n"
        "    [[ -e clock-stopped ]] && exit 0\n"
        "    sleep 0.1\n"
        "done\n"
        "echo 'no clock stop acknowledgement' >&2; exit 1"
    )


def clock_stats(root: Path, run_id: str | None = None) -> dict[str, Any]:
    counters = (
        "jumps",
        "skipped_ns",
        "longest_ns",
        "vetoes",
        "nudges",
        "wall_ahead_ns",
    )
    try:
        marker = (root / "timewarp-requested").read_text().strip()
        stats = json.loads((root / "timewarp.json").read_text())
        if (
            marker
            and (run_id is None or marker == run_id)
            and isinstance(stats, dict)
            and stats.get("run_id") == marker
            and stats.get("enabled") is True
            and type(stats.get("overflow")) is bool
            and all(
                type(stats.get(k)) is int and stats[k] >= 0 for k in counters
            )
        ):
            return stats
    except (OSError, ValueError):
        pass
    return {"incomplete": True}


def guard_tripped(stats: dict[str, Any]) -> str | None:
    """What the timewarp guard did, when it returned the run to
    ordinary time; None when it did not."""
    guard = stats.get("guard")
    if not isinstance(guard, dict) or not isinstance(
        guard.get("tripped"), dict
    ):
        return None
    tripped = guard["tripped"]
    return (
        f"timewarp stopped in {tripped.get('phase')}: it skipped "
        f"{tripped.get('skipped_ns', 0) / 1e9:.0f}s of guest time without "
        f"test-framework progress (budget {guard.get('budget_ns', 0) / 1e9:.0f}s)"
        "; the rest ran on ordinary time"
    )
