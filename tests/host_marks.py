"""Marks and fixtures for tests that assume a Linux x86_64 host, or a tool.

The suite also runs on macOS on Apple Silicon, where guest-side shell
(GNU sed, a bash newer than 3.2), /proc and the host architecture all
differ.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys

import pytest


def _gnu_sed() -> bool:
    try:
        r = subprocess.run(["sed", "--version"], capture_output=True, text=True)
    except OSError:
        return False
    return r.returncode == 0 and "GNU" in r.stdout


def _bash_major() -> int:
    """The major version of the bash on PATH, 0 without one."""
    try:
        r = subprocess.run(
            ["bash", "-c", "echo ${BASH_VERSINFO[0]}"],
            capture_output=True,
            text=True,
        )
    except OSError:
        return 0
    return int(r.stdout) if r.stdout.strip().isdigit() else 0


needs_gnu_sed = pytest.mark.skipif(
    not _gnu_sed(), reason="runs guest shell that needs GNU sed"
)
needs_bash4 = pytest.mark.skipif(
    _bash_major() < 4, reason="runs guest shell that needs bash 4"
)
needs_bash5 = pytest.mark.skipif(
    _bash_major() < 5, reason="runs guest shell that needs bash 5"
)
needs_proc = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads /proc"
)
needs_rsync = pytest.mark.skipif(
    shutil.which("rsync") is None,
    reason="copies with the real rsync, which this host lacks (install rsync)",
)


@pytest.fixture
def x86_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the host x86_64, the arch the default targets build for."""
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
