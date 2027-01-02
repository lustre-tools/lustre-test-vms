"""Popen.wait() with a timeout returns when the process ends.

Before Python 3.15 it looks for that at growing intervals of up to 50 ms,
which is a large part of what a short ssh takes, and ltvm gives a timeout to
nearly everything it runs.  Loading this makes it wait as 3.15 does, on
Linux; elsewhere it stays as it was."""

from __future__ import annotations

import contextlib
import os
import select
import subprocess
import sys
import time
from typing import Any

_popen_wait = subprocess.Popen.wait
# poll() takes milliseconds in a C int.
_LONGEST = 1_000_000.0


def _wait(self: subprocess.Popen[Any], timeout: float | None = None) -> int:
    if timeout is not None and timeout > 0 and self.returncode is None:
        end = time.monotonic() + timeout
        # Without one, as when another thread has just reaped it, the
        # ordinary way finds out.
        with contextlib.suppress(OSError):
            fd = os.pidfd_open(self.pid)
            try:
                ended = select.poll()
                ended.register(fd, select.POLLIN)
                ended.poll(min(timeout, _LONGEST) * 1000)
            finally:
                os.close(fd)
        timeout = max(0.0, end - time.monotonic())
    return _popen_wait(self, timeout)


if sys.version_info < (3, 15) and hasattr(os, "pidfd_open"):
    subprocess.Popen.wait = _wait  # type: ignore[method-assign]
