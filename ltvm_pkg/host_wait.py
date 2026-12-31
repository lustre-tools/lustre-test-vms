"""Commands waiting for room on this host, each in its turn.

VM starts (memory and CPUs), new VMs' disk space and build slots each
have their own count of what fits.  Waiting is the same for all of them
and is here: a command that finds no room joins the line for that kind
of room, looks again every few seconds and is let in in the order it
came.

Without a line the room went to whichever command looked first after it
came free.  A start that needs much then waited for hours while smaller
ones that came later passed it.

The first in line is the one that has waited longest (for disk space, on
each filesystem).  A later command, or a new one that would wait, goes
ahead of it only when there is room for both (the caller checks that,
with the first one's ``want``).  Otherwise it waits too, even
where it would fit, since the room it took would be missing for the
first.  What is held this way is bounded by HELD_SHARE.

A place in line is a file ``l-<line>-*.json`` in the registry every
user's ltvm shares (queue_share.registry_dir), locked with flock while
the command waits, so a killed one leaves the line.  A place whose
command has not looked for STALE_SECONDS (it is stopped, or hangs) keeps
its order but holds nothing.

A command that does not wait takes what room there is.  A suite queue's
guests are in no line: the queues share the host by weight
(queue_share).
"""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, NoReturn, TextIO

from . import queue_share

PREFIX = "l-"
STALE_SECONDS = 120.0
# Room is held for a command that wants at most this share of all there
# is: for a bigger one much of the host could stand idle for long.  It
# waits without its turn.
HELD_SHARE = 0.25


@dataclass(frozen=True)
class Place:
    """A command waiting in line: what for, since when, and what it
    wants, as its kind of room counts it."""

    what: str
    user: str
    pid: int
    since: float
    want: dict[str, Any]

    def describe(self) -> str:
        at = time.strftime("%H:%M", time.localtime(self.since))
        return f"{self.what} ({self.user or '?'}, waiting since {at})"


def _die(message: str) -> NoReturn:
    from .qemu_run import die

    die(message)


def _places(line: str) -> list[tuple[tuple[float, str], Place]]:
    """The live places in *line* and their order, longest waiting first."""
    out = []
    now = time.time()
    for e in queue_share.entries(
        queue_share.registry_dir(), f"{PREFIX}{line}-"
    ):
        want = e.data.get("want")
        if now - e.renewed > STALE_SECONDS or not isinstance(want, dict):
            continue
        since = min(now, queue_share.number(e.data.get("since")))
        place = Place(
            str(e.data.get("what", ""))[:200],
            str(e.data.get("user", ""))[:64],
            int(queue_share.number(e.data.get("pid"))),
            since,
            want,
        )
        out.append(((since, e.path.name), place))
    return sorted(out, key=lambda p: p[0])


class Wait:
    """One command's wait for room of the kind *line*, for up to
    *seconds* (0: it does not wait; inf: until there is room), looking
    every *poll* seconds.  *what* names it to those behind it."""

    def __init__(self, line: str, what: str, seconds: float, poll: float):
        self.line = line
        self.what = what
        self.seconds = seconds
        self.poll = poll
        self.started = time.monotonic()
        self.waited = False
        self._place: queue_share.Held | None = None
        self._order = (math.inf, "")
        self._said = 0.0

    def __enter__(self) -> Wait:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.leave()

    def leave(self) -> None:
        if self._place is not None:
            self._place.close()
            self._place = None

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def first(
        self, held_for: Callable[[dict[str, Any]], object] = lambda want: True
    ) -> Place | None:
        """Whoever has waited longest of those that came before this
        command and may have room held for what they want."""
        if self.seconds <= 0:
            return None
        for order, place in _places(self.line):
            if order < self._order and held_for(place.want):
                return place
        return None

    def again(
        self,
        short: str,
        want: dict[str, Any] | None,
        *,
        say: str,
        hint: str = "",
        can_clear: bool = True,
        say_every: float = math.inf,
        out: TextIO | None = None,
    ) -> None:
        """Wait a poll for the room *short* says is missing, in line with
        *want* (None: in no line), or end the command: at once when room
        cannot come free or it does not wait, else when its time is up.
        Prints *say* on *out* (stderr) at the first wait and every
        *say_every* seconds."""
        if not can_clear:
            _die(short)
        left = self.seconds - self.elapsed()
        if left <= 0:
            if self.waited:
                _die(f"{short}\n\ngave up after waiting {self.seconds:g}s")
            _die(short + hint)
        if want is not None:
            self._join(want)
        now = time.monotonic()
        if not self.waited or now - self._said >= say_every:
            print(say, file=out or sys.stderr, flush=True)
            self._said = now
        self.waited = True
        time.sleep(min(self.poll, left))

    def _join(self, want: dict[str, Any]) -> None:
        if self._place is not None:
            self._place.renew()
            return
        since = time.time()
        self._place = queue_share.hold(
            f"{PREFIX}{self.line}-",
            {"owner": "", "what": self.what, "since": since, "want": want},
        )
        if self._place is not None:
            self._order = (since, self._place.path.name)
