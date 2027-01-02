"""--timewarp of one command: ltvm_pkg/timewarp.py over both halves of the
clock, timewarp_module.py on the host and timewarp/guest.py in the guest,
with bash here in place of the guest's ssh, and without a clock."""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from ltvm_pkg import (
    host_dump,
    lustre_mount,
    mem_snapshot,
    suite_active,
    suite_run,
    timewarp,
    timewarp_module,
    timewarp_nodes,
    vm_commands,
    vm_exec,
)
from ltvm_pkg.vm_state import ClusterInfo, CommandError, VMInfo, load_nodes
from tests.test_parser_coverage import ltvm
from timewarp import guest

REPO = Path(__file__).parent.parent
# flock, setsid and /proc.
guest_side = pytest.mark.skipif(sys.platform != "linux", reason="/proc")

# guest.py, with files of the test's in place of the kernel's.
GUEST = """
import json, sys
from pathlib import Path
sys.path.insert(0, {repo!r})
from timewarp import guest

top = Path({top!r})
guest.PARAMS = top / "params"
guest.ACTIVE, guest.STATE = top / "active", top / "state"
guest.WORKED = top / "worked"


class Console:
    def write_text(self, text):
        with open(top / "console.log", "a") as f:
            f.write("[   10.0] " + text.removeprefix("<2>"))


def enable(directory, running=False):
    if (top / "ibt").exists():
        raise RuntimeError("--timewarp requires kernel IBT off")
    guest.STATE.touch()


def cleanup(directory=None, guard=None, **kwargs):
    guest.STATE.unlink(missing_ok=True)
    stats = dict(skipped_ns=5 * 10**9, wall_ahead_ns=2 * 10**9, guard=guard)
    guest.save(directory / "timewarp.json", stats)


guest.KMSG, guest.enable, guest.cleanup = Console(), enable, cleanup
guest.reset_clock = lambda keep_active: None
guest.external_tcp = lambda: False
sys.exit(guest.main(sys.argv[1:]))
"""


class Guest:
    """One VM, whose ssh is a bash here."""

    def __init__(self, top: Path) -> None:
        self.top = top
        self.scripts: list[str] = []
        # What to answer in place of bash, or None.
        self.instead: Callable[[str], Any] = lambda script: None
        self.at_once = False

    def ssh(
        self, ip: str, script: str, timeout: float = 120, **kw: Any
    ) -> subprocess.CompletedProcess[str]:
        self.scripts.append(script)
        r = self.instead(script)
        if r is not None:
            return r  # type: ignore[no-any-return]
        return subprocess.run(
            # A keyring of its own is the guest's affair.
            ["bash", "-c", f"type() {{ return 1; }}\n{script}"],
            input=kw.get("stdin"),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def running(self) -> bool:
        """Whether guest.py still runs for a command."""
        return any(
            not (d / "done").exists() for d in (self.top / "commands").glob("*")
        )


@pytest.fixture(params=["first", "at once"])
def tw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[Guest]:
    """The guest before its clock was first on, or after that."""
    g = Guest(tmp_path)
    g.at_once = request.param == "at once"
    if g.at_once:
        (tmp_path / "worked").touch()
    src = tmp_path / "src"
    src.mkdir()
    (src / "guest.py").write_text(
        GUEST.format(repo=str(REPO), top=g.top.as_posix())
    )
    ko = src / "ltvm_timewarp.ko"
    ko.touch()
    params = tmp_path / "params"
    params.mkdir()
    for name in ("packets", "skipped_ns"):
        (params / name).write_text("0")
    (params / "skip_limit_ns").write_text(str(timewarp.BUDGET * 10**9))
    (tmp_path / "console.log").write_text("earlier\n")
    monkeypatch.setattr(timewarp_module, "SRC", src)
    monkeypatch.setattr(timewarp_module, "build", lambda vm: ko)
    monkeypatch.setattr(timewarp_module, "COMMANDS", str(tmp_path / "commands"))
    monkeypatch.setattr(timewarp_module, "LOCK", str(tmp_path / "lock"))
    monkeypatch.setattr(timewarp_module, "ACTIVE", str(tmp_path / "active"))
    monkeypatch.setattr(timewarp_module, "STATE", str(tmp_path / "state"))
    monkeypatch.setattr(timewarp_module, "WORKED", str(tmp_path / "worked"))
    monkeypatch.setattr(suite_active, "SUITE_ROOT", str(tmp_path / "suites"))
    monkeypatch.setattr(timewarp_nodes, "CONNECTIONS", ":")
    monkeypatch.setattr(
        VMInfo, "log_path", property(lambda vm: tmp_path / "console.log")
    )
    monkeypatch.setattr(timewarp_module, "run_ssh", g.ssh)
    monkeypatch.setattr(timewarp_module, "is_running", lambda vm: True)
    yield g
    assert not g.running()


def _warp(budget: int = 1800) -> timewarp.Timewarp:
    vm = VMInfo("v", "10.0.0.1", kernel_args="nohz=on", kernel="/none")
    return timewarp.Timewarp(vm, budget)


@guest_side
def test_a_short_command_takes_one_ssh(tw: Guest) -> None:
    warp = _warp()
    r = warp.run("echo out; echo err >&2; exit 3", 60)
    assert (r.returncode, r.stdout, r.stderr) == (3, "out\n", "err\n")
    assert len(tw.scripts) == 1
    # Each use of the clock skips 5 s here, and a short command uses it only
    # to find out whether it works.
    skipped = 0.0 if tw.at_once else 5.0
    assert warp.skipped == skipped
    assert (tw.top / "worked").exists()
    warp.run("true", 60)
    assert warp.skipped == skipped and len(tw.scripts) == 2
    warp.run("sleep 0.5", 60)
    assert warp.record() == {
        "skipped_s": skipped + 5,
        "ahead_s": 2.0,
        "budget_s": 1800,
        "ran_out": False,
    }
    assert warp.report() == (
        f"timewarp: skipped {skipped + 5}s of v's idle time; its date stays "
        "2s ahead until Lustre is unloaded"
    )


@guest_side
def test_the_console_tells_of_the_end_of_a_long_one(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ssh in the meantime, as an open connection holds the clock."""
    monkeypatch.setattr(timewarp_module, "RARE_LOOKS", (50,))
    start = time.monotonic()
    r = _warp().run("sleep 1; printf end", 60)
    assert (r.returncode, r.stdout) == (0, "end")
    assert time.monotonic() - start < 20
    assert len(tw.scripts) == 2


@guest_side
def test_without_a_console_it_is_asked(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As on another host, whose logs are not here."""
    monkeypatch.setattr(
        timewarp_module.remote_host, "host_of", lambda vm: "there"
    )
    monkeypatch.setattr(timewarp_module, "LOOKS", (0.1,))
    go = tw.top / "go"
    # The command ends once it has been asked twice.
    tw.instead = lambda script: go.touch() if len(tw.scripts) > 2 else None
    r = _warp().run(f"until [ -e {go} ]; do sleep 0.05; done; printf end", 60)
    assert (r.returncode, r.stdout) == (0, "end")


@guest_side
def test_output_shows_while_the_command_runs(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timewarp_module, "LOOKS", (0.1,))
    monkeypatch.setattr(timewarp_module, "CHUNK", 4)
    go = tw.top / "go"

    class Sink(io.StringIO):
        def write(self, text: str) -> int:
            # The command waits for what it has written to arrive.
            n = super().write(text)
            if "first \N{SNOWMAN}" in self.getvalue():
                go.touch()
            return n

    sink = Sink()
    r = _warp().run(
        "printf 'first \\u2603'; until [ -e " + str(go) + " ]; do sleep 0.05; "
        "done; printf ' then last'",
        60,
        stream=sink,
    )
    assert r.returncode == 0 and r.stdout == ""
    # Whole, though a look may end within a character.
    assert sink.getvalue() == "first \N{SNOWMAN} then last"


@guest_side
def test_a_command_over_its_time_is_stopped(tw: Guest) -> None:
    left = tw.top / "left"
    with pytest.raises(subprocess.TimeoutExpired):
        _warp().run(f"sleep 30; touch {left}", 1)
    assert not tw.running() and not left.exists()


@guest_side
@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_a_host_that_gives_up_leaves_nothing_running(
    tw: Guest, error: type[BaseException]
) -> None:
    def check() -> None:
        raise error

    with pytest.raises(error):
        _warp().run("sleep 30", 60, check=check)
    assert not tw.running()


@guest_side
def test_a_guest_whose_host_is_gone_ends_by_itself(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    # So that the guest is given a second, and this side not.
    monkeypatch.setattr(timewarp_module, "GRACE", 1 - 60)

    def gone() -> None:
        raise ConnectionError

    monkeypatch.setattr(timewarp_module._Job, "stop", lambda job: None)
    with pytest.raises(ConnectionError):
        _warp().run("sleep 30", 60, check=gone)
    (run,) = (tw.top / "commands").iterdir()
    end = time.monotonic() + 20
    while tw.running() and time.monotonic() < end:
        time.sleep(0.05)
    assert (run / "done").read_text() == f"rc={128 + signal.SIGTERM}\n"
    assert "ltvm on the host went away" in (run / "err").read_text()


@guest_side
def test_what_keeps_it_from_starting_is_said(tw: Guest) -> None:
    (tw.top / "ibt").touch()
    (tw.top / "worked").unlink(missing_ok=True)
    warp = _warp()
    with pytest.raises(CommandError) as e:
        warp.run(f"touch {tw.top}/ran", 60)
    assert str(e.value) == (
        "--timewarp on v: --timewarp requires kernel IBT off"
    )
    assert warp.skipped == 0 and not (tw.top / "ran").exists()


@guest_side
def test_a_clock_that_worked_and_no_longer_does(tw: Guest) -> None:
    """The command is running by then, and goes on."""
    (tw.top / "ibt").touch()
    (tw.top / "worked").touch()
    warp = _warp()
    r = warp.run("sleep 0.5; echo end; exit 4", 60)
    assert (r.returncode, r.stdout) == (4, "end\n")
    assert r.stderr == (
        "ltvm timewarp: this runs on ordinary time: --timewarp requires "
        "kernel IBT off\n"
    )
    assert warp.record()["skipped_s"] == 0 and "incomplete" not in warp.record()


@guest_side
def test_a_started_command_is_as_ssh_starts_it(tw: Guest) -> None:
    """A shell ignores SIGINT in what it starts with "&"."""
    r = _warp().run("grep SigIgn /proc/self/status; ls -l /proc/self/fd", 60)
    ignored = int(r.stdout.split()[1], 16)
    assert not ignored & (1 << signal.SIGINT - 1 | 1 << signal.SIGTERM - 1)
    assert "/end" not in r.stdout
    assert f"{tw.top}/lock" in r.stdout


@guest_side
@pytest.mark.parametrize("wait", ["", "sleep 0.5; "], ids=["short", "long"])
def test_a_command_that_is_killed(tw: Guest, wait: str) -> None:
    r = _warp().run(f"{wait}kill -9 $$", 60)
    assert (r.returncode, r.stderr) == (128 + signal.SIGKILL, "")


@guest_side
@pytest.mark.parametrize("wait", ["", "sleep 0.5; "], ids=["short", "long"])
def test_a_command_that_kills_its_process_group(tw: Guest, wait: str) -> None:
    """The shell around it, which has its status, goes too."""
    r = _warp().run(f"{wait}kill 0; sleep 9", 60)
    assert r.returncode == 128 + signal.SIGTERM


@guest_side
@pytest.mark.parametrize("wait", ["", "sleep 0.5; "], ids=["short", "long"])
def test_a_command_has_the_last_word_on_a_signal(tw: Guest, wait: str) -> None:
    """One to its group, as a stop sends it, finds the shell around it too."""
    handler = "trap 'sleep 0.1; echo cleaned; exit 7' TERM"
    r = _warp().run(f"{handler}; {wait}kill 0; sleep 9", 60)
    assert (r.returncode, r.stdout) == (7, "cleaned\n")


@guest_side
def test_a_command_stopped_at_once(tw: Guest) -> None:
    """While its run.sh is still a shell."""
    if not tw.at_once:
        pytest.skip("it has not begun by then")
    job = timewarp_module._Job(_warp().vm, "sleep 30", 1800, 60, None)
    look = job.look

    def start(script: str, timeout: float, stdin: str | None = None) -> bool:
        # Without the wait for a short command, or for the clock.
        at = script.index("# A short command ends meanwhile")
        begun = f"until [[ -s {job.dir}/pid ]]; do sleep 0.01; done\n"
        return look(script[:at] + begun + job._look_script(), timeout, stdin)

    job.look = start  # type: ignore[method-assign]
    job.start()
    job.look = look  # type: ignore[method-assign]
    job.stop()
    assert job.rc is not None and not tw.running()


@guest_side
def test_not_beside_another(tw: Guest) -> None:
    with open(tw.top / "lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(CommandError, match="another timewarp run"):
            _warp().run("true", 60)


@guest_side
def test_not_under_a_running_suite(tw: Guest) -> None:
    run = tw.top / "suites/sanity-1"
    run.mkdir(parents=True)
    script = run / "run.sh"
    script.write_text("sleep 20\n:\n")
    suite = subprocess.Popen(["bash", str(script)])
    try:
        (run / "pid").write_text(f"{suite.pid}\n")
        with pytest.raises(CommandError, match="suite is running"):
            _warp().run("true", 60)
    finally:
        suite.kill()
        suite.wait()


@guest_side
def test_something_left_running_does_not_keep_the_clock(tw: Guest) -> None:
    """A daemon that a command starts has the lock's file open too."""
    left = _warp().run("setsid sleep 30 > /dev/null 2>&1 & echo $!", 60)
    try:
        assert _warp().run("echo again", 60).stdout == "again\n"
    finally:
        signal.raise_signal(0)
        guest.os.kill(int(left.stdout), signal.SIGKILL)


@guest_side
def test_a_panic_ends_the_wait(tw: Guest) -> None:
    def check() -> None:
        with open(tw.top / "console.log", "ab") as f:
            f.write(host_dump.PANIC_MARKER + b" - not syncing\n")

    r = _warp().run("sleep 2", 60, check=check)
    assert r.returncode == 255
    end = time.monotonic() + 20
    while tw.running() and time.monotonic() < end:
        time.sleep(0.05)


def test_a_guest_that_ssh_cannot_reach(tw: Guest) -> None:
    """As run_ssh() has it, for `vm exec` to explain."""
    tw.instead = lambda script: subprocess.CompletedProcess(
        [], 255, "", "Connection refused"
    )
    warp = _warp()
    r = warp.run("true", 60)
    assert (r.returncode, r.stderr) == (255, "Connection refused")


@guest_side
def test_a_guest_that_was_restarted_has_lost_the_command(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timewarp_module, "RARE_LOOKS", (0.1,))

    def check() -> None:
        for run in (tw.top / "commands").glob("*"):
            guest.os.kill(int((run / "pid").read_text()), signal.SIGKILL)

    r = _warp().run("sleep 0.5", 60, check=check)
    assert r.returncode == 255
    (run,) = (tw.top / "commands").iterdir()
    (run / "done").touch()


@guest_side
def test_the_directories_of_earlier_commands_go(tw: Guest) -> None:
    for _ in range(3):
        _warp().run("true", 60)
    assert len(list((tw.top / "commands").iterdir())) == 1


@guest_side
def test_other_machines_are_named(
    tw: Guest, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(
        timewarp_nodes,
        "CONNECTIONS",
        "echo ltvm-nid own 10.0.0.1@tcp; echo ltvm-nid peer 10.9.9.9@tcp",
    )
    _warp().run("true", 60)
    said = capsys.readouterr()
    assert "10.9.9.9@tcp" in said.err and not said.out


# -- what it leaves, and who puts that right -------------------------------


def _here(shell: str, top: Path) -> str:
    """A piece of the guest's shell on files of *top*."""
    return shell.replace("/run/", f"{top}/").replace("/root/", f"{top}/")


def _bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True
    )


@pytest.mark.skipif(not Path("/proc/self").exists(), reason="needs /proc")
@pytest.mark.parametrize(
    "empty, pid, what, found",
    [
        (0, "$$", "ours", True),
        # It was becoming another program.
        (3, "$$", "ours", True),
        (3, "$$", "another", False),
        # A zombie, or a thread of the kernel.
        (999, "$$", "ours", False),
        (0, "99999999", "ours", False),
        # No pid on file: this would be the kernel's command line.
        (0, "", "ours", False),
    ],
)
def test_a_process_that_execs_still_runs(
    empty: int, pid: str, what: str, found: bool, tmp_path: Path
) -> None:
    (tmp_path / "left").write_text("x" * empty)
    script = f"""\
tr() {{
    left=$(< {tmp_path}/left)
    [[ $left ]] || {{ command tr "$@"; return; }}
    echo -n "${{left#x}}" > {tmp_path}/left
}}
sleep() {{ :; }}
if {suite_active.runs(pid, '"$what"')}; then echo yes; else echo no; fi
"""
    r = subprocess.run(
        ["bash", "-c", script, "ours"],
        capture_output=True,
        text=True,
        timeout=30,
        # Not in the script, which is on the command line too.
        env={**os.environ, "what": what},
    )
    assert (r.stdout, r.stderr) == ("yes\n" if found else "no\n", "")


def _left(
    top: Path, where: str = "ltvm-timewarp.py", clean: bool = True
) -> None:
    """The guest as a command with the clock left it, 90 s ahead."""
    (top / "ltvm-timewarp.json").write_text(
        json.dumps({"target_ns": 5, "wall_ahead_ns": 90 * 10**9 + 1})
    )
    kept = top / where
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path({str(top / 'ran')!r}).write_text(' '.join(sys.argv))\n"
        + (
            f"Path({str(top / 'ltvm-timewarp.json')!r}).unlink()\n"
            if clean
            else ""
        )
    )


@guest_side
@pytest.mark.parametrize(
    "where",
    ["ltvm-timewarp.py", "ltvm-suite/sanity-1-timewarp/guest.py"],
    ids=["kept", "of a released ltvm"],
)
def test_the_date_is_put_right(tmp_path: Path, where: str) -> None:
    _left(tmp_path, where)
    r = _bash(_here(timewarp.PUT_RIGHT, tmp_path) + "exit 7")
    assert r.returncode == 7 and not r.stdout
    assert (tmp_path / "ran").read_text() == f"{tmp_path / where} --reset"
    assert r.stderr == (
        "note: the guest's date was 90s ahead since a command with "
        "timewarp, and is right again\n"
    )


@guest_side
def test_it_stays_while_lustre_is_loaded(tmp_path: Path) -> None:
    _left(tmp_path, clean=False)
    r = _bash(_here(timewarp.PUT_RIGHT, tmp_path))
    assert (r.returncode, r.stderr) == (0, "")
    said = _bash(_here(timewarp.AHEAD, tmp_path)).stdout
    assert said == "ltvm-ahead 90\n"
    state = tmp_path / "ltvm-timewarp.json"
    state.write_text('{"wall_ahead_ns": 400000000}')
    assert _bash(_here(timewarp.AHEAD, tmp_path)).stdout == ""


@guest_side
def test_nobody_touches_a_clock_that_is_on(tmp_path: Path) -> None:
    _left(tmp_path)
    with open(tmp_path / "ltvm-timewarp.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _bash(_here(timewarp.PUT_RIGHT, tmp_path)).returncode == 0
        assert not (tmp_path / "ran").exists()
        r = _bash(_here(timewarp.NOT_ON, tmp_path))
        assert r.returncode == 125 and "with timewarp" in r.stderr
    # Ahead is no reason to refuse anything.
    assert _bash(_here(timewarp.NOT_ON, tmp_path)).returncode == 0


@guest_side
def test_nothing_to_put_right(tmp_path: Path) -> None:
    for shell in (timewarp.PUT_RIGHT, timewarp.AHEAD, timewarp.NOT_ON):
        r = _bash("PATH=\n" + _here(shell, tmp_path))
        assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert not any(tmp_path.iterdir())


@guest_side
def test_a_suite_started_by_the_wrong_date_is_timed_by_the_right_one(
    tmp_path: Path,
) -> None:
    """`started` is the age of the run, and how long it took."""
    _left(tmp_path)
    (tmp_path / "started").write_text("10090\n")
    date = (
        f"date() {{ [[ -e {tmp_path}/ltvm-timewarp.json ]] "
        "&& echo 10095 || echo 10005; }\n"
    )
    lines = "\n".join(suite_run._clock_lines(str(tmp_path)))
    assert _bash(date + _here(lines, tmp_path)).returncode == 0
    assert (tmp_path / "started").read_text() == "10000\n"


def test_who_is_told(capsys: pytest.CaptureFixture[str]) -> None:
    timewarp.ahead("v", "up\nltvm-ahead 12\n", "it is put right later")
    timewarp.ahead("v", "up\n", "never said")
    timewarp.notes("noise\nnote: the guest's date was 5s ahead\n")
    assert capsys.readouterr().err == (
        "note: v's date is 12s ahead since a command with timewarp; it is "
        "put right later\nnote: the guest's date was 5s ahead\n"
    )


# -- the commands ----------------------------------------------------------

# What a released ltvm's create --timewarp recorded.
CAPABLE = "nohz=on ibt=off"


def _args(*words: str) -> argparse.Namespace:
    return ltvm.parse_cli(ltvm.build_parser(), list(words))  # type: ignore[no-any-return]


@pytest.fixture
def vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> VMInfo:
    vm = VMInfo("v", "10.0.0.1", os_id="rocky9", kernel_args=CAPABLE)
    monkeypatch.setattr(VMInfo, "load", staticmethod(lambda name, **kw: vm))
    monkeypatch.setattr(ClusterInfo, "all_names", staticmethod(list))
    monkeypatch.setattr(timewarp_module, "check_platform", lambda *a: None)
    monkeypatch.setattr(timewarp, "payload", lambda vm, script: script)
    return vm


def test_a_budget_alone_is_an_error(vm: VMInfo) -> None:
    assert timewarp.Timewarp.of(_args("llmount", "v"), "v") is None
    with pytest.raises(CommandError, match="needs --timewarp"):
        timewarp.Timewarp.of(
            _args("llmount", "v", "--timewarp-budget", "5"), "v"
        )
    args = _args("llmount", "v", "--timewarp", "--timewarp-budget", "0")
    warp = timewarp.Timewarp.of(args, "v")
    assert warp and warp.budget == 0


def test_what_a_vm_cannot_have(vm: VMInfo) -> None:
    args = _args("llmount", "v", "--timewarp")
    vm.ost_pi = "4k"
    with pytest.raises(CommandError, match="NVMe PI"):
        timewarp.Timewarp.of(args, "v")
    vm.ost_pi, vm.disks_from = "", "w"
    with pytest.raises(CommandError, match="use a single VM"):
        timewarp.Timewarp.of(args, "v")
    vm.disks_from, vm.kernel_args = "", "ibt=off"
    with pytest.raises(CommandError, match="create it again with"):
        timewarp.Timewarp.of(args, "v")


def test_exec(
    vm: VMInfo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    done = subprocess.CompletedProcess("", 4, "said\n", "")
    ran = timewarp_module.Ran(done, skipped=7)
    monkeypatch.setattr(timewarp, "run", lambda *a: ran)
    monkeypatch.setattr(vm_exec, "is_running", lambda vm: True)
    monkeypatch.setattr(vm_exec, "run_ssh", Mock(side_effect=AssertionError))
    args = _args("vm", "exec", "--json", "--timewarp", "v", "x")
    assert vm_exec.cmd_exec(args) == 4
    said = capsys.readouterr()
    doc = json.loads(said.out)
    assert doc["stdout"] == "said\n" and doc["timewarp"]["skipped_s"] == 7
    assert said.err.startswith("timewarp: skipped")


def test_a_watched_script_runs_under_it(
    vm: VMInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    warp = Mock()
    warp.run.return_value = subprocess.CompletedProcess("", 2, "", "")
    watch = lustre_mount._NodeWatch([], 30, warp)
    monkeypatch.setattr(
        lustre_mount, "run_ssh", Mock(side_effect=AssertionError)
    )
    assert watch.run("v", "command", "llmount.sh", quiet=True) == 2
    (command, left), how = warp.run.call_args
    assert command == "command" and 0 < left <= 30
    assert how["stream"] is None


def test_a_deploy_without_a_mount_has_no_use_for_it(
    vm: VMInfo, capsys: pytest.CaptureFixture[str]
) -> None:
    c = load_nodes("v", "vm")
    args = ("deploy-lustre", "v", "--lustre-tree", "/t", "--timewarp")
    with pytest.raises(SystemExit):
        lustre_mount.before_deploy(c, _args(*args))
    assert "needs --mount" in capsys.readouterr().err
    warp = lustre_mount.before_deploy(c, _args(*args, "--quick-mount"))
    assert warp and warp.vm is vm


# -- the VM's setting ------------------------------------------------------


@pytest.mark.parametrize(
    "on, option, want",
    [
        (False, [], None),
        (False, ["--no-timewarp"], None),
        (False, ["--timewarp"], True),
        (True, [], False),
        (True, ["--no-timewarp"], None),
        (True, ["--timewarp"], True),
    ],
)
def test_the_option_wins_over_the_setting(
    vm: VMInfo, on: bool, option: list[str], want: bool | None
) -> None:
    """*want* is whether it was asked for by the option, None for ordinary
    time."""
    vm.timewarp = on
    for words in (
        ["llmount"],
        ["llumount"],
        ["vm", "exec"],
        ["deploy-lustre", "--mount"],
        ["suite", "run"],
    ):
        after = {"exec": ["true"], "run": ["sanity"]}.get(words[-1], [])
        warp = timewarp.Timewarp.of(_args(*words, *option, "v", *after), "v")
        assert (warp and warp.asked) == want


@pytest.mark.parametrize(
    "words",
    [
        ["suite", "queue"],
        ["suite", "flake", "sanity", "1"],
    ],
)
def test_queues_do_not_follow_it(words: list[str]) -> None:
    assert _args(*words).timewarp is False


def test_a_setting_that_cannot_be_followed(
    vm: VMInfo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vm.timewarp = True
    for field, value in (("ost_pi", "4k"), ("disks_from", "w")):
        setattr(vm, field, value)
        assert timewarp.Timewarp.of(_args("llmount", "v"), "v") is None
        assert capsys.readouterr().err.startswith(
            "note: v runs this on ordinary time, though timewarp is on for it"
        )
        setattr(vm, field, "")
    run = Mock(side_effect=timewarp.NotOn("another suite is running"))
    monkeypatch.setattr(timewarp, "run", run)
    warp = timewarp.Timewarp.of(_args("llmount", "v"), "v")
    assert warp
    assert warp.run("true", 5) is None and warp.run("true", 5) is None
    run.assert_called_once()
    warp.say()
    assert capsys.readouterr().err.count("\n") == 1
    warp = timewarp.Timewarp.of(_args("llmount", "v", "--timewarp"), "v")
    assert warp
    with pytest.raises(CommandError, match="another suite is running"):
        warp.run("true", 5)


def test_what_ran_by_the_setting_says_so(
    vm: VMInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So that nobody takes dd's numbers there for real ones."""
    done = timewarp_module.Ran(subprocess.CompletedProcess("", 0), skipped=5)
    monkeypatch.setattr(timewarp, "run", lambda *a: done)
    vm.timewarp = True
    warp = timewarp.Timewarp.of(_args("llmount", "v"), "v")
    assert warp and warp.report() == ""
    warp.run("dd", 5)
    assert warp.report() == (
        "timewarp: skipped 5.0s of v's idle time (it is on for this VM), so "
        "times taken there are not real; --no-timewarp is ordinary time"
    )


def test_the_switch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(timewarp_module, "check_platform", lambda *a: None)
    vm = VMInfo("v", "10.0.0.1", os_id="rocky9", kernel_args=CAPABLE)
    vm.save()
    assert "TIMEWARP" not in vm.info_path.read_text()

    def switch(*words: str) -> dict[str, Any]:
        args = _args("vm", "timewarp", "--json", "v", *words)
        assert vm_commands.cmd_timewarp(args) == 0
        return dict(json.loads(capsys.readouterr().out))

    assert switch() == {
        "name": "v",
        "timewarp": False,
        "capable": True,
        "why_not": "",
    }
    assert switch("on")["timewarp"] and switch()["timewarp"]
    assert "\nTIMEWARP=1\n" in vm.info_path.read_text()
    vm = VMInfo.load("v")
    vm.save()
    assert VMInfo.load("v").timewarp
    assert not switch("off")["timewarp"] and not switch()["timewarp"]
    vm_commands.cmd_timewarp(_args("vm", "timewarp", "v"))
    assert capsys.readouterr().out == "v: timewarp is off\n"


@pytest.mark.parametrize(
    "fields, why",
    [
        ({"kernel_args": ""}, "create it again with"),
        ({"share_disks": True}, "use a single VM"),
    ],
)
def test_a_vm_that_cannot_be_switched_on(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], why: str
) -> None:
    monkeypatch.setattr(timewarp_module, "check_platform", lambda *a: None)
    fields = {"os_id": "rocky9", "kernel_args": CAPABLE, **fields}
    VMInfo("v", "10.0.0.1", **fields).save()
    with pytest.raises(CommandError, match=why):
        vm_commands.cmd_timewarp(_args("vm", "timewarp", "v", "on"))
    assert not VMInfo.load("v").timewarp
    # An old setting can go.
    assert vm_commands.cmd_timewarp(_args("vm", "timewarp", "v", "off")) == 0


@pytest.mark.parametrize(
    "words",
    [
        ["vm", "timewarp", "c"],
        ["vm", "timewarp", "c", "on"],
        ["llmount", "--timewarp", "c"],
        ["vm", "exec", "--timewarp", "c", "true"],
    ],
)
def test_a_clusters_name_says_why_not(words: list[str]) -> None:
    ClusterInfo("c", nodes=[{"name": "c-1"}, {"name": "c-2"}]).save()
    with pytest.raises(CommandError, match="cannot be used on a cluster: each"):
        if "timewarp" in words:
            vm_commands.cmd_timewarp(_args(*words))
        else:
            timewarp.Timewarp.of(_args(*words), "c")
    assert timewarp.Timewarp.of(_args("llmount", "c"), "c") is None


def test_a_snapshot_neither_keeps_nor_needs_it() -> None:
    vm = VMInfo("v", "10.0.0.1")
    saved = mem_snapshot.config_of(vm)
    assert "timewarp" not in saved
    assert mem_snapshot.config_changes(saved, replace(vm, timewarp=True)) == []


def test_exec_falls_back(
    vm: VMInfo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    vm.timewarp = True
    monkeypatch.setattr(
        timewarp, "run", Mock(side_effect=timewarp.NotOn("a suite runs"))
    )
    monkeypatch.setattr(vm_exec, "is_running", lambda vm: True)
    ssh = Mock(return_value=subprocess.CompletedProcess("", 6, "said", ""))
    monkeypatch.setattr(vm_exec, "run_ssh", ssh)
    assert vm_exec.cmd_exec(_args("vm", "exec", "--json", "v", "x")) == 6
    said = capsys.readouterr()
    assert "timewarp" not in json.loads(said.out)
    assert said.err.count("\n") == 1 and "a suite runs" in said.err


@pytest.mark.parametrize(
    "kind, needed, certain",
    [
        ("empty pipe", True, False),
        ("written pipe", True, True),
        ("closed pipe", False, False),
        ("file", True, True),
        ("read file", False, False),
        ("null", False, False),
    ],
)
def test_who_needs_standard_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    needed: bool,
    certain: bool,
) -> None:
    """ssh passes ours on.  A command under it has none."""
    r, w = os.pipe()
    if kind == "written pipe":
        os.write(w, b"x")
    path = Path(os.devnull)
    if "file" in kind:
        path = tmp_path / "in"
        path.write_text("x")
    f = open(path, "rb")
    if kind == "read file":
        f.seek(0, os.SEEK_END)
    if kind == "closed pipe":
        os.close(w)
    kept = os.dup(0)
    try:
        os.dup2(r if "pipe" in kind else f.fileno(), 0)
        assert bool(vm_exec._reads_stdin(False)) is needed
        assert bool(vm_exec._reads_stdin(True)) is certain
    finally:
        os.dup2(kept, 0)
        os.close(kept)
        f.close()
        os.close(r)
        if kind != "closed pipe":
            os.close(w)


def test_suite_run_follows_it(
    vm: VMInfo, capsys: pytest.CaptureFixture[str]
) -> None:
    t = suite_run.SuiteTarget("v", "vm", "v", ["v"])
    args = _args("suite", "run", "v", "sanity")
    assert not suite_run._run_warped(t, args, False)
    vm.timewarp = True
    warp = suite_run._run_warped(t, args, False)
    assert warp and not warp.asked
    assert not suite_run._run_warped(t, args, True)
    assert "--wait-census" in capsys.readouterr().err
    cluster = suite_run.SuiteTarget("c", "cluster", "v", ["v", "w"])
    assert not suite_run._run_warped(cluster, args, False)
    # It does on a VM that was not created for it, as it always has.
    vm.kernel_args = ""
    args.timewarp = True
    warp = suite_run._run_warped(t, args, False)
    assert warp and warp.asked
    assert "it skips less" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        suite_run._run_warped(cluster, args, False)


def test_a_suite_runs_on_ordinary_time_where_the_guest_refuses(
    vm: VMInfo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """If it only follows the VM's setting.  A suite that has started with
    the clock could not go on without it."""
    ok = timewarp_module.Ran(subprocess.CompletedProcess("true", 0, "", ""))
    run = Mock(return_value=ok)
    monkeypatch.setattr(timewarp, "run", run)
    assert suite_run._clock_goes_on(timewarp.Timewarp(vm, asked=False))
    assert "--no-timewarp is ordinary time" in capsys.readouterr().err
    for refusal, why in (
        (timewarp_module.NotOn("cannot mask chronyd"), "cannot mask chronyd"),
        (subprocess.TimeoutExpired("true", 60), "more than a minute"),
    ):
        run.side_effect = refusal
        follows = timewarp.Timewarp(vm, asked=False)
        assert not suite_run._clock_goes_on(follows)
        assert why in capsys.readouterr().err
    # By the option it is not tried: the run fails, and says why.
    run.reset_mock()
    assert suite_run._clock_goes_on(timewarp.Timewarp(vm, asked=True))
    run.assert_not_called()
