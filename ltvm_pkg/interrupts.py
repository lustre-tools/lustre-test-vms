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

# While this is not None a signal is noted in it: see deferred().
_noted: list[int] | None = None
_handling = False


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


def outlive_terminal() -> None:
    """Let what is still printed go nowhere instead of raise."""
    sys.stdout = _Tolerant(sys.stdout)
    sys.stderr = _Tolerant(sys.stderr)


def ignore(*, children: bool = True) -> None:
    """Ignore them all for a cleanup, and, with *children*, in what it
    starts: a process inherits SIG_IGN, and no handler."""
    if threading.current_thread() is threading.main_thread():
        for s in SIGNALS:
            signal.signal(
                s, signal.SIG_IGN if children else lambda signum, frame: None
            )


@contextlib.contextmanager
def undoable() -> Iterator[None]:
    """For the block of a `try` whose handler undoes it, inside handled().
    Nothing interrupts that handler, whatever ended the block, and it can
    print though the terminal is gone."""
    try:
        yield
    except BaseException:
        if _handling and threading.current_thread() is threading.main_thread():
            ignore()
            outlive_terminal()
        raise


@contextlib.contextmanager
def deferred() -> Iterator[None]:
    """Hold back the KeyboardInterrupt of handled() to the end of the
    block: for a process that is started and then noted down."""
    global _noted
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _noted = []
    try:
        yield
    finally:
        noted, _noted = _noted, None
        if noted:
            signal.raise_signal(noted[0])


@contextlib.contextmanager
def handled(*, children: bool = True) -> Iterator[None]:
    """Raise KeyboardInterrupt at the first SIGINT, SIGTERM or SIGHUP and
    ignore the ones after it, so that the cleanup runs to its end.

    The children started from then on ignore them too, such as the ssh
    that destroys a half made VM.  *children* is False when another thread
    may be about to start a build, which a SIGINT has to stop.  Inside
    another one this does nothing.
    """
    global _handling
    if _handling or (threading.current_thread() is not threading.main_thread()):
        yield
        return
    # One that is ignored already (nohup) stays ignored.
    mine = [s for s in SIGNALS if signal.getsignal(s) != signal.SIG_IGN]

    def first(signum: int, frame: Any) -> None:
        if _noted is not None:
            _noted.append(signum)
            return
        ignore(children=children)
        outlive_terminal()
        raise KeyboardInterrupt

    streams = sys.stdout, sys.stderr
    old = {s: signal.signal(s, first) for s in mine}
    _handling = True
    try:
        yield
    finally:
        _handling = False
        for s, handler in old.items():
            signal.signal(s, handler)
        sys.stdout, sys.stderr = streams
