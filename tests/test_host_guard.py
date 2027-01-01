"""conftest.py keeps every test off the host it runs on."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

# Each that is not ok would change the host, or a guest on it.
TESTS = """\
import contextlib, os, subprocess, sys
import pytest

def test_runs_it():
    subprocess.run(["sudo", "-n", "ip", "link", "del", "tap-none"])

def test_handles_the_error():
    with contextlib.suppress(BaseException):
        subprocess.run(["ip", "link", "del", "tap-none"])

def test_by_its_path():
    with contextlib.suppress(BaseException):
        subprocess.run(["/bin/mount", "--version"])

def test_in_a_child():
    subprocess.run([sys.executable, "-c", "import os; os.system('sudo -V')"])

def test_sets_a_sysctl():
    with contextlib.suppress(BaseException):
        subprocess.run(["sysctl", "-n", "kernel.ostype=none"])

def test_sets_a_sysctl_in_a_child():
    subprocess.run(["sh", "-c", "sysctl -w kernel.ostype=none"])

def test_ok_reads_a_sysctl():
    for argv in (["sysctl"], ["sh", "-c", 'sysctl "$@"', "sh"]):
        r = subprocess.run([*argv, "-n", "kernel.ostype"], capture_output=True)
        assert r.stdout == b"Linux\\n"

@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_signals_another_process():
    with contextlib.suppress(BaseException):
        os.kill(os.getppid(), 28)

def test_ok_a_stand_in(tmp_path, monkeypatch):
    (tmp_path / "ip").write_text("#!/bin/sh\\n")
    (tmp_path / "ip").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    subprocess.run(["ip", "link", "del", "tap-none"], check=True)

def test_ok_its_own_process():
    for session in (False, True):
        p = subprocess.Popen(["sleep", "60"], start_new_session=session)
        (os.killpg if session else os.kill)(p.pid, 15)
        assert p.wait() == -15

@pytest.mark.host_tools("mount")
def test_ok_marked():
    subprocess.run(["mount", "--version"], check=True)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="names Linux's tools")
@pytest.mark.host_tools()  # Takes the outer run's refusals out of PATH.
def test_reaching_the_host_fails_the_test(tmp_path: Path) -> None:
    (tmp_path / "test_it.py").write_text(TESTS)
    r = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-p", "tests.conftest"),
            *("-p", "no:cacheprovider", "--no-cov", "-q", "-rA"),
            *("-c", "pyproject.toml", "--rootdir", tmp_path),
            *("--basetemp", tmp_path / "tmp", tmp_path / "test_it.py"),
        ],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
    )
    bad = {
        line.split("::")[1].split()[0]
        for line in r.stdout.splitlines()
        if line.startswith(("FAILED", "ERROR")) and "::" in line
    }
    named = {
        line.split("(")[0].removeprefix("def ")
        for line in TESTS.splitlines()
        if line.startswith("def test_")
    }
    assert named, r.stdout
    assert bad == {n for n in named if "_ok_" not in n}, r.stdout
