"""Fair sharing of one host between the suite queues running on it.

Pooled admission (mem_pool) admits whoever asks first, so the first
queue on a host takes all of it and a second waits until the first is
done.  Under ``[memory] packing = pooled`` the queues now share the
host by weighted max-min fairness:

- A queue's use is the larger of its share of the memory the queues
  may use and its share of the CPU they may use (dominant resource
  fairness).  Its memory is what pooled packing counts its running
  guests at; its CPU is what they are expected to burn
  (mem_pool.CPU_PRIORS).
- The memory the queues may use is what pooled admission would still
  admit now plus what the queues' own guests are counted at.  Ordinary
  VMs, builds, other users' QEMUs and the reserve are not a queue's:
  they are admitted as before and leave the queues less to share.  The
  CPU they may use is ``packing_cpu_target`` of the host's CPUs, less
  what the host burns beyond the queues' guests.
- Each running queue is entitled to weight / (sum of weights) of that
  (``ltvm suite queue --weight``, default 1).  A queue that asks for
  less leaves the rest to the others (work conserving).
- When room frees, it goes to the waiting queue furthest below its
  share: a queue's new guest waits while another queue that is waiting
  for room has less use per unit of weight, unless the room is enough
  for both (yield_to).  A queue reuses a machine for its next job, so
  when a job ends on a machine of a queue that would still be further
  above its share than a waiting queue without the machine, and the
  room would not take the waiting queue's next machine, the machine is
  destroyed instead (release_to).  A new queue so reaches its share as
  the others' jobs finish.  Nothing is evicted to make room for it,
  though queue guests are evictable, so that is a possible later step.
- The nodes of a cluster whose first nodes already run are never held:
  a cluster held half made would hold its memory and do nothing.

Queues find each other through a registry every user on the host
shares, beside the build slots (build_budget): ``/var/tmp/ltvm-queues``,
``[memory] queue_registry`` in /etc/ltvm.conf or LTVM_QUEUE_REGISTRY.
A running queue holds an flock on its file ``q-*.json`` (owner id,
weight, directory, pid, target); a create waiting for room, at the
queue's gate or in ``launch_qemu``, holds one on a ``w-*.json`` (owner
id, the memory and CPU it waits for).  A file whose lock can be taken
belongs to a process that is gone: it is ignored and removed when this
user may.  A file that cannot be read or parsed is ignored, so that
queue gets no share and its guests count as load outside the queues,
as an ordinary VM's do.
"""

from __future__ import annotations

import configparser
import contextlib
import errno
import fcntl
import json
import math
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import site_config

REGISTRY_ENV = "LTVM_QUEUE_REGISTRY"
DEFAULT_REGISTRY = Path("/var/tmp/ltvm-queues")
QUEUE_PREFIX = "q-"
WAIT_PREFIX = "w-"
# A file under its hidden name this old was left by a killed process.
LEFTOVER_SECONDS = 60
# The most of an entry that is read: a big cluster's names each node.
ENTRY_BYTES = 1 << 20
# Set by a suite queue on its ltvm children: the machine (VM or
# cluster) they make, so a node of a cluster already partly running is
# not held (admission._share_shortfall).
MACHINE_ENV = "LTVM_QUEUE_MACHINE"
MIN_WEIGHT = 0.01
MAX_WEIGHT = 1000.0


# -- the arithmetic -------------------------------------------------------


@dataclass(frozen=True)
class Capacity:
    """What the running queues share: memory (MiB) and CPUs."""

    mem_mb: int
    cpus: float


@dataclass
class QueueUse:
    """A running queue, what it uses, and whether it waits for room."""

    owner: str
    weight: float = 1.0
    mem_mb: int = 0
    cpus: float = 0.0
    guests: int = 0
    waiting: bool = False
    # The smallest machine one of its waiting creates asks for.
    want_mb: int = 0
    want_cpus: float = 0.0
    info: dict[str, Any] = field(default_factory=dict)


def dominant(cap: Capacity, mem_mb: float, cpus: float) -> float:
    """The larger of *mem_mb*'s share of the queues' memory and
    *cpus*'s share of their CPU."""
    shares = [0.0]
    if cap.mem_mb > 0:
        shares.append(mem_mb / cap.mem_mb)
    if cap.cpus > 0:
        shares.append(cpus / cap.cpus)
    return max(shares)


def use_of(cap: Capacity, q: QueueUse) -> float:
    return dominant(cap, q.mem_mb, q.cpus)


def entitled(queues: list[QueueUse]) -> dict[str, float]:
    """Each queue's weight over the sum of the weights."""
    total = sum(q.weight for q in queues)
    return {q.owner: (q.weight / total if total else 0.0) for q in queues}


def fair_shares(cap: Capacity, queues: list[QueueUse]) -> dict[str, float]:
    """Weighted max-min fair shares of the capacity (as dominant
    shares, summing to at most 1): a queue that is not waiting asks for
    what it uses now, one that is waiting for as much as it can get.
    Water filling: the queues asking for less than their weight's part
    of what is left get what they ask, and the rest is split again
    among the others."""
    demand = {
        q.owner: math.inf if q.waiting else use_of(cap, q) for q in queues
    }
    out: dict[str, float] = {}
    left = 1.0
    active = list(queues)
    while active:
        weights = sum(q.weight for q in active)
        level = left / weights if weights else 0.0
        small = [q for q in active if demand[q.owner] <= level * q.weight]
        if not small:
            for q in active:
                out[q.owner] = level * q.weight
            break
        for q in small:
            out[q.owner] = demand[q.owner]
            left = max(0.0, left - demand[q.owner])
        active = [q for q in active if q not in small]
    return out


def yield_to(
    cap: Capacity,
    me: QueueUse,
    need_mb: int,
    need_cpus: float,
    room_mb: float,
    room_cpus: float,
    queues: list[QueueUse],
) -> QueueUse | None:
    """The queue a new guest of *me* (counted at *need_mb* and
    *need_cpus*) should wait for, or None to go ahead.  *room_mb* and
    *room_cpus* are what admission has room for now, before it.

    It waits for the waiting queue with the least use per unit of
    weight, if that is less than *me*'s and the room left after *me*'s
    guest would not take that queue's next machine.  A queue whose
    machine would not fit in everything the queues share is not waited
    for: it could never be admitted."""
    mine = use_of(cap, me) / me.weight
    best: QueueUse | None = None
    best_use = math.inf
    for q in queues:
        if q.owner == me.owner or not q.waiting:
            continue
        theirs = use_of(cap, q) / q.weight
        if theirs >= mine or theirs >= best_use:
            continue
        if q.want_mb > cap.mem_mb or (cap.cpus > 0 and q.want_cpus > cap.cpus):
            continue
        if room_mb - need_mb >= q.want_mb and (
            room_cpus - need_cpus >= q.want_cpus
        ):
            continue
        best, best_use = q, theirs
    return best


def release_to(
    cap: Capacity,
    me: QueueUse,
    machine_mb: int,
    machine_cpus: float,
    room_mb: float,
    room_cpus: float,
    queues: list[QueueUse],
) -> QueueUse | None:
    """The queue a running machine of *me*'s (counted at *machine_mb*
    and *machine_cpus*) should be given up for as its job ends, or
    None to keep it: as yield_to, with *me*'s use taken without the
    machine, so two queues at their shares do not hand a machine back
    and forth."""
    without = QueueUse(
        me.owner,
        me.weight,
        max(0, me.mem_mb - machine_mb),
        max(0.0, me.cpus - machine_cpus),
    )
    return yield_to(cap, without, 0, 0.0, room_mb, room_cpus, queues)


def capacity(
    room_mb: int,
    queues: list[QueueUse],
    cpus: int,
    cpu_target: float,
    busy: float | None,
) -> Capacity:
    """What the queues share: *room_mb* (what pooled admission still
    admits) plus what their guests are counted at, and *cpu_target* of
    *cpus* less what the host burns beyond the queues' guests (their
    expected burn; *busy* is the host's busy share, None unknown)."""
    mem = max(0, room_mb) + sum(q.mem_mb for q in queues)
    top = cpu_target * cpus
    if busy is not None:
        theirs = sum(q.cpus for q in queues)
        top -= max(0.0, busy * cpus - theirs)
    return Capacity(mem, max(0.0, top))


def describe(cap: Capacity, queues: list[QueueUse]) -> list[dict[str, Any]]:
    """Each queue's weight, entitled share, fair share now and use, for
    ``ltvm host capacity`` and the queue's status."""
    ent = entitled(queues)
    fair = fair_shares(cap, queues)
    out = []
    for q in queues:
        out.append(
            {
                **q.info,
                "owner": q.owner,
                "weight": q.weight,
                "waiting": q.waiting,
                "guests": q.guests,
                "mem_mb": q.mem_mb,
                "cpus": round(q.cpus, 2),
                "use": round(use_of(cap, q), 4),
                "share": round(ent[q.owner], 4),
                "fair_share": round(fair[q.owner], 4),
            }
        )
    return out


# -- the registry ---------------------------------------------------------

_warned: set[str] = set()


def _warn(problem: str) -> None:
    import sys

    if problem not in _warned:
        _warned.add(problem)
        print(f"warning: {problem}", file=sys.stderr)


def configured_dir() -> Path:
    env = os.environ.get(REGISTRY_ENV, "").strip()
    if env:
        return Path(env)
    try:
        parser = site_config.load(interpolation=False)
        raw = parser.get("memory", "queue_registry", fallback="").strip()
    except configparser.Error:
        raw = ""
    return Path(raw) if raw else DEFAULT_REGISTRY


_dir_cache: dict[Path, Path] = {}


def registry_dir() -> Path:
    """The registry to use: the configured one, or a per-user one (fair
    among this user's queues only) when it cannot be used."""
    from .build_budget import _usable_dir

    want = configured_dir()
    if want in _dir_cache:
        return _dir_cache[want]
    chosen = want
    why = _usable_dir(want)
    if why:
        from .host_uninstall import cache_dir

        chosen = cache_dir() / "queues"
        _warn(
            f"queue registry at {want} cannot be used ({why}); sharing "
            f"the host among this user's queues only, in {chosen}"
        )
        chosen.mkdir(parents=True, exist_ok=True)
    _dir_cache[want] = chosen
    return chosen


@dataclass(frozen=True)
class Entry:
    """A registry file whose holder is alive."""

    name: str
    renewed: float  # when its holder last wrote or renewed it
    data: dict[str, Any]


def _live(directory: Path, prefix: str) -> list[dict[str, Any]]:
    return [e.data for e in entries(directory, prefix)]


def entries(directory: Path, prefix: str) -> list[Entry]:
    """The readable entries in *directory* named *prefix*\\*.json whose
    holder is alive (its lock is held).  A file whose lock can be taken
    is skipped, and removed when this user may; one that cannot be
    opened or parsed is skipped.  The hidden files a killed Held left
    are removed too."""
    out: list[Entry] = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for name in names:
        hidden = name.startswith(f".{prefix}")
        if not ((hidden or name.startswith(prefix)) and name.endswith(".json")):
            continue
        path = directory / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
            else:
                # A new hidden one is about to be locked by its maker.
                age = time.time() - os.fstat(fd).st_mtime
                if not hidden or age > LEFTOVER_SECONDS:
                    with contextlib.suppress(OSError):
                        path.unlink()
                continue
            if hidden:
                continue
            try:
                data = json.loads(os.read(fd, ENTRY_BYTES) or b"null")
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict) and isinstance(data.get("owner"), str):
                out.append(Entry(name, os.fstat(fd).st_mtime, data))
        finally:
            os.close(fd)
    return out


def _weight(value: Any) -> float:
    try:
        w = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(w) or w <= 0:
        return 1.0
    return min(MAX_WEIGHT, max(MIN_WEIGHT, w))


def number(value: Any) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) and n > 0 else 0.0


def running(directory: Path | None = None) -> list[QueueUse]:
    """The live queues in the registry, with whether each waits for
    room (and for how much); their use is filled in by the caller.  One
    owner registered twice (a queue resumed while its old runner
    lingers) counts once."""
    d = directory or registry_dir()
    waits: dict[str, list[dict[str, Any]]] = {}
    for w in _live(d, WAIT_PREFIX):
        waits.setdefault(w["owner"], []).append(w)
    out: dict[str, QueueUse] = {}
    for e in _live(d, QUEUE_PREFIX):
        owner = e["owner"]
        if owner in out:
            continue
        mine = waits.get(owner, [])
        smallest = min(mine, key=lambda w: number(w.get("want_mb")), default={})
        out[owner] = QueueUse(
            owner,
            _weight(e.get("weight")),
            waiting=bool(mine),
            want_mb=int(number(smallest.get("want_mb"))),
            want_cpus=number(smallest.get("want_cpus")),
            info={
                "queue_dir": str(e.get("queue_dir", ""))[:4096],
                "pid": int(number(e.get("pid"))),
                "user": str(e.get("user", ""))[:64],
                "started": number(e.get("started")) or None,
                "target_minutes": number(e.get("target_minutes")) or None,
            },
        )
    return list(out.values())


_seq_lock = threading.Lock()
_seq = [0]


class Held:
    """A registry file this process holds the lock on."""

    def __init__(self, directory: Path, prefix: str, data: dict[str, Any]):
        from .build_budget import _open_shared, _user

        with _seq_lock:
            _seq[0] += 1
            n = _seq[0]
        name = (
            f"{prefix}{_user()}-{os.getpid()}-{threading.get_ident()}-{n}.json"
        )
        self.path = directory / name
        # _live() removes an entry it finds unlocked and skips an empty
        # one, so the file gets its entry name only once it is locked and
        # written.
        new = directory / f".{name}"
        self.fd = _open_shared(new, os.O_RDWR | os.O_CREAT | os.O_EXCL)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX)
            self.write(data)
            new.rename(self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                new.unlink()
            os.close(self.fd)
            raise

    def write(self, data: dict[str, Any]) -> None:
        text = json.dumps(data).encode()
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, text, 0)

    def renew(self) -> None:
        """Say the holder still looks at what it waits for."""
        with contextlib.suppress(OSError):
            os.utime(self.fd)

    def close(self) -> None:
        if self.fd < 0:
            return
        with contextlib.suppress(OSError):
            self.path.unlink()
        os.close(self.fd)
        self.fd = -1


def hold(prefix: str, data: dict[str, Any]) -> Held | None:
    """A *prefix* entry of this process's in the registry, there until
    the handle is closed; None when it cannot be written."""
    from .build_budget import _user

    try:
        return Held(
            registry_dir(),
            prefix,
            {"pid": os.getpid(), "user": _user(), **data},
        )
    except OSError:
        return None


def register(
    owner: str,
    qdir: Path,
    weight: float,
    target_minutes: float | None = None,
) -> Held | None:
    """Enter a running queue in the registry for as long as the returned
    handle is open; None when the registry cannot be written."""
    from .build_budget import _user

    try:
        return Held(
            registry_dir(),
            QUEUE_PREFIX,
            {
                "owner": owner,
                "queue_dir": str(qdir),
                "weight": _weight(weight),
                "pid": os.getpid(),
                "user": _user(),
                "started": time.time(),
                "target_minutes": target_minutes,
            },
        )
    except OSError as e:
        _warn(f"cannot enter the queue in the registry: {e}")
        return None


def wait_marker(owner: str, want_mb: int, want_cpus: float) -> Held | None:
    """Say a create of *owner*'s waits for room, for as long as the
    returned handle is open; None when it cannot be written."""
    return hold(
        WAIT_PREFIX,
        {
            "owner": owner,
            "want_mb": int(want_mb),
            "want_cpus": round(float(want_cpus), 3),
            "since": time.time(),
        },
    )


@contextlib.contextmanager
def waiting(owner: str, want_mb: int, want_cpus: float) -> Iterator[None]:
    held = wait_marker(owner, want_mb, want_cpus)
    try:
        yield
    finally:
        if held is not None:
            held.close()
