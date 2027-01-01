"""Containers that build modules: module_build, and who starts others."""

from __future__ import annotations

import ast
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import build_budget as bb
from ltvm_pkg import build_timeout, build_volumes, module_build, podman_run

PACKAGE = Path(module_build.__file__).parent

# Every function of ltvm that puts together a `podman run`.  A new build
# container belongs in module_build, or else here with the function that
# takes its slot.
SLOT_TAKEN_BY = {
    "module_build.run": "module_build.run",
    "lustre_build._podman_argv": "lustre_build._run_build",
    "kernel_build._build_kernel_upstream": "kernel_build._run_kernel_podman",
    "kernel_build._build_kernel_deb": "kernel_build._run_kernel_podman",
    "kernel_build._build_kernel_suse": "kernel_build._run_kernel_podman",
    "kernel_build._build_kernel_srpm": "kernel_build._run_kernel_podman",
}
NO_SLOT = {
    "image_build._prebuild_tools_native": "it compiles, and should have one",
    "image_build._selinux_labels": "reads the image",
    "image_build._export_to_ext4": "writes the image file",
    "image_build._get_package_manifest": "reads the image",
    "cli.build.cmd_build_shell": "the user's own shell",
}


def _functions() -> Iterator[tuple[str, ast.FunctionDef]]:
    for path in PACKAGE.rglob("*.py"):
        module = ".".join(path.relative_to(PACKAGE).with_suffix("").parts)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef):
                yield f"{module}.{node.name}", node


def _runs_podman(fn: ast.FunctionDef) -> bool:
    """Whether it holds a list with "podman", "run"."""
    for node in ast.walk(fn):
        if isinstance(node, (ast.List, ast.Tuple)):
            words = [getattr(e, "value", None) for e in node.elts]
            if ("podman", "run") in zip(words, words[1:]):
                return True
    return False


def test_every_build_container_has_a_slot_or_a_reason() -> None:
    functions = dict(_functions())
    found = {name for name, fn in functions.items() if _runs_podman(fn)}
    assert found == {*SLOT_TAKEN_BY, *NO_SLOT}
    for name in set(SLOT_TAKEN_BY.values()):
        source = ast.unparse(functions[name])
        assert "build_budget.slot(" in source, name
        assert "run_podman_with_cleanup" in source, name


# Runs the container's script here, without one.
FAKE_PODMAN = """\
#!/bin/bash
args=$*
if [ "$1" != run ]; then
    echo "$args" >> "$FAKE_LOG"
    [ "$1" != "$FAKE_CTRL_C_AT" ] || kill -INT $PPID
    [ "$1" != rm ] || touch "$FAKE_LOG.gone"
    exit 0
fi
while [ $# -gt 0 ]; do
    [ "$1" = --cidfile ] && echo cid123 > "$2"
    [ "$1" = -c ] && script=$2
    case $1 in *:/ltvm-built) built=${1%:/ltvm-built} ;; esac
    shift
done
script=${script//\\/ltvm-built/$built}
# Last: the tests take it for a container that runs.
echo "$args" >> "$FAKE_LOG"
eval "$script"
"""

UNTIL_REMOVED = (
    'for i in $(seq 400); do [ -e "$FAKE_LOG.gone" ] && exit 1; '
    "sleep 0.05; done"
)


@pytest.fixture
def podman(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the fake podman logs its command lines."""
    exe = tmp_path / "bin" / "podman"
    exe.parent.mkdir()
    exe.write_text(FAKE_PODMAN)
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
    log = tmp_path / "podman.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv(bb.SLOTS_ENV, str(tmp_path / "slots"))
    return log


def _run(script: str, **kw: Any) -> str:
    """Why it failed."""
    return module_build.run(
        "kfabric", "5.14", "img", script, ["/a:/src"], **kw
    ).why


class TestRun:
    def test_a_build_that_works(self, podman: Path, capfd: Any) -> None:
        assert _run("echo compiling") == ""
        [cmd] = podman.read_text().splitlines()
        assert "-v /a:/src" in cmd
        assert f"--timeout {build_timeout.MODULE}" in cmd
        assert "-e JOBS=1 " in cmd
        out, err = capfd.readouterr()
        # `suite run` prints the run id there and nothing else.
        assert out == ""
        assert "compiling" not in err

    def test_a_build_that_fails_says_why(self, podman: Path) -> None:
        why = _run("seq 100; echo 'a.c:1: error' >&2; exit 2")
        assert why.splitlines()[-3:] == ["100", "a.c:1: error", "rc=2"]
        assert len(why.splitlines()) == module_build._TAIL_LINES + 1
        assert _run("exit 2") == "rc=2"

    def test_one_that_is_shown(self, podman: Path, capfd: Any) -> None:
        """ZFS, MOFED and DKMS, which the user waits for."""
        why = _run("echo compiling; echo 'a.c:1: error' >&2; false", show=True)
        out, err = capfd.readouterr()
        assert out.endswith("\ncompiling\n")
        assert err == "a.c:1: error\n"
        assert why == "rc=1"

    @pytest.mark.parametrize("show", [True, False])
    def test_a_lost_socket(self, podman: Path, show: bool) -> None:
        """podman on macOS can exit 126 with an EOF after the build, and
        in the middle of it."""
        lost = "echo 'Error: wait for container cid123: EOF' >&2; exit 126"
        assert _run(f"true && touch /ltvm-built/yes; {lost}", show=show) == ""
        assert _run(f"true; {lost}", show=show).endswith("rc=126")
        # with another error than that one
        why = _run("touch /ltvm-built/yes; exit 126", show=show)
        assert why == "rc=126"

    def test_the_kernel_goes_through_a_volume(
        self, podman: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On macOS, where a bind mount of the tree is slow."""
        monkeypatch.setattr(
            build_volumes, "kernel_tree_mount", lambda tree, tag: "volume"
        )
        assert _run("true", kernel=(Path("/tree"), "/kernel")) == ""
        assert "-v volume:/kernel:ro" in podman.read_text()

    def test_starting_comes_after_the_wait(self, podman: Path) -> None:
        """MOFED then deletes its last good set."""
        seen: list[bool] = []
        t = threading.Thread(
            target=lambda: _run("true", starting=lambda: seen.append(True))
        )
        with bb.slot("lustre", want=bb._usable_cpus()):
            t.start()
            time.sleep(0.3)
            assert seen == [] and not podman.exists()
        t.join(20)
        assert seen == [True]

    def test_out_of_memory(self, podman: Path) -> None:
        why = _run(f"exit {bb.OOM_EXIT}")
        assert "ran out of memory" in why
        assert "--jobs" not in why

    def test_out_of_time(
        self, podman: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(build_timeout.ENV, "1")
        why = _run("sleep 1.1; exit 255")
        assert "stopped at its 1s limit" in why

    @pytest.mark.parametrize(
        "sig, ends_with",
        [(signal.SIGINT, KeyboardInterrupt), (signal.SIGTERM, SystemExit)],
    )
    def test_a_signal_removes_the_container(
        self, podman: Path, sig: int, ends_with: type[BaseException]
    ) -> None:
        def when_running() -> None:
            _wait_for(podman)
            os.kill(os.getpid(), sig)

        t = threading.Thread(target=when_running)
        t.start()
        with pytest.raises(ends_with):
            _run(UNTIL_REMOVED)
        t.join()
        assert "rm -f --time 0 cid123" in podman.read_text()


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 20
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.exists()


def test_a_workers_container_goes_with_the_process(
    podman: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A suite queue builds ltvm_timewarp.ko in a thread, which can have
    no signal handler: the container goes as the process ends, whatever
    Ctrl-C comes then."""
    monkeypatch.setenv("FAKE_CTRL_C_AT", "exec")
    code = f"""
        import sys, threading, time
        from pathlib import Path
        from ltvm_pkg.podman_run import run_podman_with_cleanup
        threading.Thread(
            target=run_podman_with_cleanup,
            args=(["podman", "run", "img", "-c", {UNTIL_REMOVED!r}],),
            daemon=True,
        ).start()
        while not Path({str(podman)!r}).exists():
            time.sleep(0.02)
        sys.exit(3)
    """
    r = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=PACKAGE.parent,
        timeout=60,
    )
    assert r.returncode == 3
    assert "rm -f --time 0 cid123" in podman.read_text()


def test_a_finished_worker_leaves_nothing_for_the_exit(
    podman: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left: list[Any] = []
    monkeypatch.setattr(podman_run.atexit, "register", left.append)
    monkeypatch.setattr(podman_run.atexit, "unregister", left.remove)
    got: list[tuple[str, int]] = []
    t = threading.Thread(target=lambda: got.append((_run("true"), len(left))))
    t.start()
    t.join()
    assert got == [("", 0)]


class TestWithoutWaiting:
    """timewarp's build: the VM and its locks wait for it."""

    @pytest.fixture(autouse=True)
    def _full(
        self, podman: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self.slots = tmp_path / "slots"
        monkeypatch.setattr(bb, "_usable_cpus", lambda: 8)
        monkeypatch.setattr(bb, "POLL_SECONDS", 0.01)

    def _running(self) -> list[tuple[str, int]]:
        with bb._admission(self.slots):
            return [
                (h.kind, h.jobs)
                for h in bb.live_slots(self.slots)
                if not h.waiting
            ]

    def test_starts_beside_a_full_set_of_builds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, int]] = []

        def runner(cmd: list[str], **kw: Any) -> Any:
            seen.extend(self._running())
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(module_build, "run_podman_with_cleanup", runner)
        got: list[str] = []
        t = threading.Thread(
            target=lambda: got.append(_run("true", wait=False))
        )
        with bb.slot("lustre", want=8):
            t.start()
            t.join(20)
            assert got == [""]
        # and the others count it
        assert sorted(seen) == [("kfabric", 1), ("lustre", 8)]

    def test_others_wait_their_turn(self, podman: Path) -> None:
        got: list[str] = []
        t = threading.Thread(target=lambda: got.append(_run("true")))
        with bb.slot("lustre", want=8):
            t.start()
            time.sleep(0.3)
            assert got == [] and not podman.exists()
        t.join(20)
        assert got == [""]
