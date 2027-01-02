"""--timewarp of one command: ltvm_pkg/timewarp.py over both halves of the
clock, timewarp_module.py on the host and timewarp/guest.py in the guest,
with bash here in place of the guest's ssh, and without a clock."""

from __future__ import annotations

import argparse
import fcntl
import io
import json
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from ltvm_pkg import (
    host_dump,
    lustre_mount,
    qemu_run,
    suite_run,
    timewarp,
    timewarp_module,
    timewarp_nodes,
    vm_commands,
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


class Console:
    def write_text(self, text):
        with open(top / "console.log", "a") as f:
            f.write("[   10.0] " + text.removeprefix("<2>"))


def enable(directory):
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


@pytest.fixture
def tw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Guest]:
    g = Guest(tmp_path)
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
    monkeypatch.setattr(suite_run, "SUITE_ROOT", str(tmp_path / "suites"))
    monkeypatch.setattr(timewarp_nodes, "CONNECTIONS", ":")
    monkeypatch.setattr(
        VMInfo, "log_path", property(lambda vm: tmp_path / "console.log")
    )
    monkeypatch.setattr(timewarp_module, "run_ssh", g.ssh)
    monkeypatch.setattr(qemu_run, "is_running", lambda vm: True)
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
    warp.run("true", 60)
    assert warp.record() == {
        "skipped_s": 10.0,
        "ahead_s": 2.0,
        "budget_s": 1800,
        "ran_out": False,
    }
    assert warp.report() == (
        "timewarp: skipped 10.0s of v's idle time; its date stays 2s ahead "
        "until Lustre is unloaded"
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
def test_a_line_that_did_not_arrive_is_said_again(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Something else wrote to the console meanwhile."""
    monkeypatch.setattr(timewarp_module, "RARE_LOOKS", (50,))
    read = host_dump.Console.read
    torn = []

    def reads(console: host_dump.Console) -> None:
        read(console)
        if not torn and b" ended" in console.tail:
            torn.append(console.tail)
            console.tail = console.tail.replace(b" ended", b" [  OK  ] ended")

    monkeypatch.setattr(host_dump.Console, "read", reads)
    start = time.monotonic()
    assert _warp().run("sleep 1", 60).returncode == 0
    assert torn and time.monotonic() - start < 20
    log = (tw.top / "console.log").read_text()
    assert log.count(" ended") == 2


@guest_side
def test_without_a_console_it_is_asked(
    tw: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As on another host, whose logs are not here."""
    monkeypatch.setattr(
        timewarp_module.remote_host, "host_of", lambda vm: "there"
    )
    monkeypatch.setattr(timewarp_module, "LOOKS", (0.1,))
    r = _warp().run("sleep 0.6; printf end", 60)
    assert (r.returncode, r.stdout) == (0, "end")
    assert len(tw.scripts) > 2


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
    monkeypatch.setattr(timewarp_module, "GRACE", 1)

    def gone() -> None:
        raise ConnectionError

    monkeypatch.setattr(timewarp_module._Job, "stop", lambda job: None)
    with pytest.raises(ConnectionError):
        _warp().run("sleep 30", 0.9, check=gone)
    (run,) = (tw.top / "commands").iterdir()
    end = time.monotonic() + 20
    while tw.running() and time.monotonic() < end:
        time.sleep(0.05)
    assert (run / "done").read_text() == f"rc={128 + signal.SIGTERM}\n"
    assert "ltvm on the host went away" in (run / "err").read_text()


@guest_side
def test_what_keeps_it_from_starting_is_said(tw: Guest) -> None:
    (tw.top / "ibt").touch()
    warp = _warp()
    with pytest.raises(CommandError) as e:
        warp.run("touch ran", 60)
    assert str(e.value) == (
        "--timewarp on v: --timewarp requires kernel IBT off"
    )
    assert warp.skipped == 0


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
        "--timewarp, and is right again\n"
    )


@guest_side
def test_it_stays_while_lustre_is_loaded(tmp_path: Path) -> None:
    _left(tmp_path, clean=False)
    r = _bash(_here(timewarp.PUT_RIGHT, tmp_path))
    assert (r.returncode, r.stderr) == (0, "")
    said = _bash(_here(timewarp.AHEAD, tmp_path)).stdout
    assert said == "ltvm-ahead 90\n"


@guest_side
def test_nobody_touches_a_clock_that_is_on(tmp_path: Path) -> None:
    _left(tmp_path)
    with open(tmp_path / "ltvm-timewarp.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _bash(_here(timewarp.PUT_RIGHT, tmp_path)).returncode == 0
        assert not (tmp_path / "ran").exists()
        r = _bash(_here(timewarp.NOT_ON, tmp_path))
        assert r.returncode == 125 and "--timewarp" in r.stderr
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
        "note: v's date is 12s ahead since a command with --timewarp; it is "
        "put right later\nnote: the guest's date was 5s ahead\n"
    )


# -- the commands ----------------------------------------------------------


def _args(*words: str) -> argparse.Namespace:
    return ltvm.parse_cli(ltvm.build_parser(), list(words))  # type: ignore[no-any-return]


@pytest.fixture
def vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> VMInfo:
    vm = VMInfo("v", "10.0.0.1", os_id="rocky9")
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


def test_exec(
    vm: VMInfo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess("", 4, "said\n", ""))
    monkeypatch.setattr(timewarp.Timewarp, "run", run)
    monkeypatch.setattr(vm_commands, "is_running", lambda vm: True)
    monkeypatch.setattr(
        vm_commands, "run_ssh", Mock(side_effect=AssertionError)
    )
    args = _args("vm", "exec", "--json", "--timewarp", "v", "x")
    assert vm_commands.cmd_exec(args) == 4
    said = capsys.readouterr()
    doc = json.loads(said.out)
    assert doc["stdout"] == "said\n" and doc["timewarp"]["skipped_s"] == 0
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
