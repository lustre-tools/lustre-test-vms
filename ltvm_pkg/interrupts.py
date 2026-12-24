"""Ctrl-C, a kill and a lost terminal, handled alike by a command that
makes something it must unmake when it does not finish."""

from __future__ import annotations

import contextlib
import signal
import sys
import threading
from collections.abc import Iterator
from typing import Any

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class _Tolerant:
    """A stream whose reader may be gone, as after a hangup."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        with contextlib.suppress(OSError, ValueError):
            self._stream.write(text)
        return len(text)

    def flush(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def ignore() -> None:
    """Ignore them all, for a cleanup inside handled(), which restores
    them."""
    if threading.current_thread() is threading.main_thread():
        for s in SIGNALS:
            signal.signal(s, signal.SIG_IGN)


@contextlib.contextmanager
def handled() -> Iterator[None]:
    """Raise KeyboardInterrupt at the first SIGINT, SIGTERM or SIGHUP and
    ignore the ones after it, here and in the children started from
    then on, so that the cleanup runs to its end."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    # One that is ignored already (nohup) stays ignored.
    mine = [s for s in SIGNALS if signal.getsignal(s) != signal.SIG_IGN]

    def first(signum: int, frame: Any) -> None:
        ignore()
        sys.stdout = _Tolerant(sys.stdout)
        sys.stderr = _Tolerant(sys.stderr)
        raise KeyboardInterrupt

    streams = sys.stdout, sys.stderr
    old = {s: signal.signal(s, first) for s in mine}
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
        sys.stdout, sys.stderr = streams
