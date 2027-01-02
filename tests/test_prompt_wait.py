"""Popen.wait() with a timeout (ltvm_pkg/prompt_wait.py)."""

from __future__ import annotations

import os
import subprocess
import time

import pytest

import ltvm_pkg  # noqa: F401


@pytest.mark.skipif(
    not hasattr(os, "pidfd_open"), reason="it waits as before there"
)
def test_the_end_is_seen_at_once() -> None:
    """Not at the next of the looks, which are 50 ms apart by then."""
    late = []
    for _ in range(5):
        p = subprocess.Popen(["sh", "-c", "sleep 0.27; date +%s.%N"], stdout=-1)
        p.wait(timeout=30)
        assert p.stdout is not None
        late.append(time.time() - float(p.stdout.read()))
        p.stdout.close()
    assert min(late) < 0.02


def test_a_timeout_still_raises() -> None:
    p = subprocess.Popen(["sleep", "30"])
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        p.wait(timeout=0.2)
    assert 0.2 <= time.monotonic() - start < 5
    p.kill()
    assert p.wait(timeout=30) == -9
    assert p.wait(timeout=30) == -9


def test_one_that_was_reaped_elsewhere() -> None:
    p = subprocess.Popen(["true"])
    os.waitpid(p.pid, 0)
    assert p.wait(timeout=5) == 0
