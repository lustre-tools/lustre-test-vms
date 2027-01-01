"""Remove fork templates that no queue has used for a while.

A queue drops stale templates and holds the cache to its limit, but only
while it runs, so what the last one left stayed until `ltvm clean`.  Each
queue therefore starts this as it ends (``python -m ltvm_pkg.fork_idle
CACHE``).  It waits until a template was last forked
``LTVM_FORK_CACHE_IDLE`` minutes ago, removes it, and ends when none are
left.  A template a VM still runs from, or a queue holds, stays until it
is free.

One waiter serves every queue of a user: it takes a lock, and another
that cannot get it exits at once.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from .fork_cache import Cache

log = logging.getLogger("ltvm.fork_idle")

SETTING = "LTVM_FORK_CACHE_IDLE"
#: Long enough to run the next queue on the same build from them.
DEFAULT_MINUTES = 15
#: Before looking again at a template that is due but in use.
RECHECK = 120.0


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def idle_minutes() -> int | None:
    """How long an unused template is kept; None: for good."""
    raw = os.environ.get(SETTING, "").strip()
    if raw == "never":
        return None
    if raw.isascii() and raw.isdigit():
        return int(raw)
    if raw:
        log.warning(
            "%s=%r is neither a whole number of minutes nor `never`; using %d",
            SETTING,
            raw,
            DEFAULT_MINUTES,
        )
    return DEFAULT_MINUTES


def schedule(cache: Cache) -> None:
    """Start the waiter, detached, if there is anything to wait for."""
    if idle_minutes() is None or not cache.ages():
        return
    repo = Path(__file__).resolve().parent.parent
    path = [str(repo), os.environ.get("PYTHONPATH", "")]
    with contextlib.suppress(OSError):
        subprocess.Popen(
            [sys.executable, "-m", "ltvm_pkg.fork_idle", str(cache.root)],
            cwd=repo,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(filter(None, path)),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def wait_and_remove(cache: Cache, minutes: int) -> None:
    """Remove each template once it is idle, until none are left."""
    while True:
        for t in cache.unused(minutes / 1440):
            with contextlib.suppress(OSError):
                cache.remove_unused(t.path, minutes / 1440)
        if not (ages := cache.ages()):
            return
        _sleep(max(minutes * 60 - max(ages), RECHECK))


def main(root: Path) -> int:
    cache = Cache(root)
    if (minutes := idle_minutes()) is None:
        return 0
    # Again after the lock is free: a queue that ended just before found
    # it taken and left its templates to this waiter.
    while cache.ages():
        lock = cache.lock("idle", fcntl.LOCK_EX)
        if lock is None:
            return 0
        with lock:
            wait_and_remove(cache, minutes)
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
