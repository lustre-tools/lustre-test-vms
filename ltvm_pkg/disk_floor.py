"""Free disk space for new VMs: how much a machine is expected to
write, and whether the filesystems holding the VM disks have room for
one more.  `ltvm create` refuses (or with --wait waits) when one would
keep less than the floor, counting what every admitted machine on the
host has yet to write (disk_reserve); `ltvm suite queue` counts its
running machines too.

A queue at --max-vms 36 on Sookie filled the 295G filesystem holding
/opt/qemu-vms/overlays to 0 bytes on 2026-12-17.  QEMU then paused every
guest on the host in its io-error state, other users' included.  The
queue now creates a machine only while each filesystem its disks go on
keeps a floor free after the new machine and the queue's running ones
have grown to what they are expected to hold (`Room`), and its
watcher sends QMP cont to its own guests QEMU paused on a write error
once the space is back.

Nothing here assumes where the VM directory is: the filesystems are
whatever holds vm_state.OVERLAYS (LTVM_VM_DIR moves it) and a
`--disk-dir` given through --create-opt or --cluster-create-opt.
"""

from __future__ import annotations

import configparser
import math
import os
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    host_wait,
    mem_packing,
    resource_estimate,
    site_config,
    suite_shape,
)
from .vm_state import DISK_SIZE_BYTES

if TYPE_CHECKING:
    from . import disk_reserve

GIB = 1 << 30
MIB = 1 << 20
# What create and the queue keep free on each filesystem holding VM
# disks, unless --disk-floor or `[storage] vm_free_floor` says otherwise.
# 0 turns the check off.
DEFAULT_FLOOR = 15 * GIB
GUARD = GIB
SITE_SECTION = "storage"
SITE_KEY = "vm_free_floor"
# What a node's root overlay is expected to grow to: the deployed
# Lustre (about 400 MB of staging, more with ZFS), the test framework's
# logs and crash dumps.  wb10-dne, a DNE VM used for weeks, holds 3.4G.
ROOT_GROWTH = 3 * GIB
# The share of a data disk's size a test run is expected to write.  The
# disks are sparse (truncate) and mkfs discards them, so a disk holds
# what the tests wrote and nothing more; sanity fills OSTs in places.
DATA_FILL = 0.5
# How often a create waiting for disk space looks again.
POLL_SECONDS = 10

_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*$", re.IGNORECASE)
_UNITS = {"": GIB, "K": 1 << 10, "M": MIB, "G": GIB, "T": 1 << 40}


class SizeError(ValueError):
    pass


def parse_size(text: str | int | float) -> int:
    """Bytes from `15G`, `500M`, `1T`; a bare number is GiB."""
    if isinstance(text, (int, float)):
        return int(text)
    m = _SIZE.match(str(text))
    if not m:
        raise SizeError(
            f"{text!r} is not a size (a number with M, G or T, e.g. 15G)"
        )
    return int(float(m[1]) * _UNITS[m[2].upper()])


def fmt(nbytes: float) -> str:
    if abs(nbytes) >= GIB:
        return f"{nbytes / GIB:.1f}G"
    return f"{nbytes / MIB:.0f}M"


_warned: set[str] = set()


def site_floor() -> int | None:
    """`[storage] vm_free_floor` from /etc/ltvm.conf, or None.  A bad
    value warns once and is ignored, as the other site settings are."""
    site = site_config.path()
    try:
        parser = site_config.load()
        raw = parser.get(SITE_SECTION, SITE_KEY, fallback="").strip()
    except configparser.Error as e:
        _warn(f"ignoring [{SITE_SECTION}] in {site}: {e}")
        return None
    if not raw:
        return None
    try:
        return parse_size(raw)
    except SizeError as e:
        _warn(f"ignoring [{SITE_SECTION}] {SITE_KEY} in {site}: {e}")
        return None


def _warn(problem: str) -> None:
    if problem not in _warned:
        _warned.add(problem)
        print(f"warning: {problem}", file=sys.stderr)


def floor_of(cfg: dict[str, Any]) -> int:
    """The floor: --disk-floor (cfg["disk_floor"]), else the site's,
    else 15G."""
    if cfg.get("disk_floor") is not None:
        return parse_size(cfg["disk_floor"])
    site = site_floor()
    return DEFAULT_FLOOR if site is None else site


def new_machine(
    data_dir: Path,
    root: int,
    data: int,
    nodes: Iterable[str],
    name: str = "",
    root_dir: Path | None = None,
    *,
    ram_dir: Path | None = None,
    ram: dict[str, int] | None = None,
) -> disk_reserve.Machine:
    """A VM (or a cluster of VMs *nodes*) expected to write *root* bytes
    of overlays and *data* bytes of data disks."""
    from . import disk_reserve

    nodes = tuple(nodes)
    return disk_reserve.Machine(
        name or nodes[0],
        nodes,
        root_dir or overlays_dir(),
        root,
        data_dir,
        data,
        ram_dir=ram_dir,
        ram=ram or {},
    )


def create_shortfall(
    floor: int,
    machine: disk_reserve.Machine,
    statvfs: Callable[[str], Any] | None = None,
    line: host_wait.Wait | None = None,
    extra_root: int = 0,
) -> str | None:
    """Why `ltvm create` should not make *machine* now, or None, which
    also reserves its room for this process, host wide (disk_reserve).
    Those ahead in *line* go first while there is no room for both."""
    from . import disk_reserve

    first, held = (
        disk_reserve.in_line(machine, line, statvfs) if line else (None, [])
    )
    r = disk_reserve.admit(
        floor, machine, statvfs=statvfs, held=held, extra_root=extra_root
    )
    if r is None or r.ok:
        return None
    what = "cluster" if len(machine.nodes) > 1 else "VM"
    ahead = (
        f", with {first.describe()} first in line" if r.held and first else ""
    )
    return (
        f"not enough free disk space for a new {what}{ahead}: {r.reason}.  "
        f"Running VMs' disks grow as their tests write; free space, pass "
        f"--disk-floor SIZE (0 turns the check off), or --wait SECONDS"
    )


def wait_for_room(
    floor: int, machine: disk_reserve.Machine, wait_seconds: int
) -> float:
    """Reserve *machine*'s disk space, waiting up to *wait_seconds* for
    it, or end the command.  The seconds spent waiting."""
    with host_wait.Wait(
        "disk", machine.name, wait_seconds, POLL_SECONDS
    ) as wait:
        while short := create_shortfall(floor, machine, line=wait):
            wait.again(
                short,
                machine.as_dict(),
                say=f"{machine.name}: waiting up to {wait_seconds}s for "
                "disk space",
            )
        return wait.elapsed() if wait.waited else 0.0


def disk_dir_of(opts: Iterable[str]) -> Path | None:
    """The `--disk-dir` among create options, if any."""
    opts = list(opts)
    out: Path | None = None
    for i, o in enumerate(opts):
        if o == "--disk-dir" and i + 1 < len(opts):
            out = Path(opts[i + 1])
        elif o.startswith("--disk-dir="):
            out = Path(o.partition("=")[2])
    return out


def overlays_dir() -> Path:
    from .vm_state import OVERLAYS

    return OVERLAYS


def data_disks(spec: dict[str, Any]) -> int:
    """How many data disks a machine of shape *spec* is made with."""
    if spec["kind"] == suite_shape.SINGLE:
        mdt, ost = suite_shape.single_disks(spec)
        return int(mdt) + int(ost)
    return sum(
        node.mdt_slots + node.ost_disks
        for node in suite_shape.cluster_nodes("x", spec)
    )


def disk_size(spec: dict[str, Any]) -> int:
    d = spec.get("disk")
    if not d:
        return DISK_SIZE_BYTES
    try:
        return parse_size(d)
    except SizeError:
        return DISK_SIZE_BYTES


def _option_values(
    spec: dict[str, Any], cfg: dict[str, Any], flag: str
) -> list[str]:
    """The values of create option *flag* a queue passes for *spec*."""
    opts = suite_shape.create_opts(cfg, spec["kind"])
    return [
        arg.partition("=")[2] if "=" in arg else opts[i + 1]
        for i, arg in enumerate(opts)
        if arg.startswith(flag + "=") or (arg == flag and i + 1 < len(opts))
    ]


def target_bytes(spec: dict[str, Any], cfg: dict[str, Any]) -> int:
    """Capacity of the Lustre disks after create option overrides."""
    sizes = _option_values(spec, cfg, "--disk-size")
    size = parse_size(
        sizes[-1]
        if sizes
        else spec.get("disk") or cfg.get("disk_size") or DISK_SIZE_BYTES
    )
    if spec["kind"] == suite_shape.CLUSTER:
        disks = data_disks(spec)
        opts = suite_shape.create_opts(cfg, spec["kind"])
        if spec["mgs"] == "combined" and "--mgt-disk" in opts:
            disks += 1
    else:
        mdt, ost = suite_shape.single_disks(spec)
        mdts = _option_values(spec, cfg, "--mdt-disks")
        osts = _option_values(spec, cfg, "--ost-disks")
        disks = int(mdts[-1] if mdts else mdt) + int(osts[-1] if osts else ost)
    return disks * size


def nvme_bytes(spec: dict[str, Any], cfg: dict[str, Any]) -> int:
    """The size of the --nvme disks a machine of shape *spec* gets."""
    if spec["kind"] == suite_shape.SINGLE:
        return sum(
            parse_size(size) for size in _option_values(spec, cfg, "--nvme")
        )
    clients = sum(
        node.is_client for node in suite_shape.cluster_nodes("x", spec)
    )
    drives = _option_values(spec, cfg, "--client-nvme")
    named = _option_values(spec, cfg, "--node-nvme")
    return clients * sum(parse_size(size) for size in drives) + sum(
        parse_size(item.partition("=")[2]) for item in named
    )


def data_growth(capacity: int, preallocate: bool) -> int:
    """Preallocated drives need their full size before the guest boots."""
    return capacity if preallocate else int(capacity * DATA_FILL)


def preallocated(spec: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return any(
        opt.partition("=")[0] == "--disk-prealloc"
        for opt in suite_shape.create_opts(cfg, spec["kind"])
    )


@dataclass(frozen=True)
class Growth:
    """What a machine is expected to hold once its jobs have run: its
    root overlays, and its data disks (on --disk-dir when given)."""

    root: int
    data: int

    @classmethod
    def of(
        cls, spec: dict[str, Any], cfg: dict[str, Any] | None = None
    ) -> Growth:
        cfg = cfg or {}
        nodes = len(suite_shape.node_names("x", spec))
        try:
            capacity = target_bytes(spec, cfg) + nvme_bytes(spec, cfg)
        except (TypeError, ValueError):
            # Leave diagnostics for invalid pass-through options to create.
            capacity = data_disks(spec) * disk_size(spec)
        return cls(
            nodes * ROOT_GROWTH, data_growth(capacity, preallocated(spec, cfg))
        )

    def where(self, root_dir: Path, data_dir: Path) -> list[tuple[Path, int]]:
        return [(root_dir, self.root), (data_dir, self.data)]

    @classmethod
    def capacity(cls, spec: dict[str, Any], cfg: dict[str, Any]) -> Growth:
        """The provisioned disks, with room for qcow2 metadata."""
        from .vm_state import ROOT_SIZE_BYTES

        nodes = len(suite_shape.node_names("x", spec))
        root_args = _option_values(spec, cfg, "--root-size")
        root = parse_size(
            root_args[-1]
            if root_args
            else spec.get("root_size")
            or cfg.get("root_size")
            or ROOT_SIZE_BYTES
        )
        # The queue's internal snapshot can pin a second copy of the root.
        root_copies = 2 if suite_shape.uses_snapshots(cfg, spec) else 1
        return cls(
            nodes * root_copies * (root + root // 64 + 16 * MIB),
            target_bytes(spec, cfg) + nvme_bytes(spec, cfg),
        )


def allocated(paths: Iterable[Path]) -> int:
    """Bytes the files hold on disk (sparse holes not counted)."""
    total = 0
    for p in paths:
        try:
            total += os.stat(p).st_blocks * 512
        except OSError:
            continue
    return total


@dataclass
class Fs:
    """One filesystem the queue's disks go on."""

    path: Path
    free: int
    # Still to come from the queue's running machines.
    owed: int = 0
    paths: list[Path] = field(default_factory=list)


@dataclass
class Room:
    """Whether one more machine fits, and the numbers behind it."""

    ok: bool
    floor: int
    filesystems: list[Fs]
    need: dict[str, int]
    # Filesystems below the floor now, before anything new.
    low: list[Fs]
    reason: str = ""
    guard: int = 0
    evicting: set[Path] = field(default_factory=set)
    # There is room, but not beside the first in line's.
    held: bool = False
    read_shared_bases: Callable[[], dict[str, int]] = field(
        default=dict, repr=False, compare=False
    )

    @cached_property
    def shared_bases(self) -> dict[str, int]:
        return self.read_shared_bases()

    def as_dict(self) -> dict[str, Any]:
        return {
            "floor": self.floor,
            "guard": self.guard,
            "ok": self.ok,
            "reason": self.reason,
            "shared_bases": self.shared_bases,
            "filesystems": [
                {
                    "path": str(f.path),
                    "free": f.free,
                    "owed": f.owed,
                    "low": f in self.low,
                }
                for f in self.filesystems
            ],
        }


# The host's statvfs; tests/conftest.py replaces it, so no test depends
# on the free space of the machine it runs on.
_statvfs: Callable[[str], Any] = os.statvfs


def free_bytes(path: Path, statvfs: Callable[[str], Any] | None = None) -> int:
    st = (statvfs or _statvfs)(str(path))
    return int(st.f_bavail) * int(st.f_frsize)


def total_bytes(path: Path, statvfs: Callable[[str], Any] | None = None) -> int:
    st = (statvfs or _statvfs)(str(_existing(path)))
    return int(st.f_blocks) * int(st.f_frsize)


def _existing(path: Path) -> Path:
    """The nearest directory that exists at or above *path*."""
    p = path
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def device_of(path: Path) -> int | None:
    try:
        return os.stat(_existing(path)).st_dev
    except OSError:
        return None


@dataclass(frozen=True)
class DiskClaim:
    machine: str
    path: Path
    estimate: resource_estimate.Estimate
    capacity: int
    files: list[Path] | None = None


@dataclass
class Remaining:
    mean: float = 0
    spread: float = 0
    capacity: int = 0

    def add(
        self, estimate: resource_estimate.Estimate, capacity: int, held: int
    ) -> None:
        left = max(0, capacity - held)
        self.mean += min(left, max(0, estimate.mean - held))
        self.spread += min(left, estimate.spread)
        self.capacity += left


def packing_k() -> float:
    packing = mem_packing.settings()
    return (
        packing.k
        if packing is not None and packing.pooled
        else mem_packing.DEFAULT_K
    )


def outlier(
    estimate: resource_estimate.Estimate, capacity: int, k: float
) -> int:
    return min(
        capacity,
        math.ceil(
            max(estimate.peak + 128 * MIB, estimate.mean + k * estimate.spread)
        ),
    )


def outgrown(
    estimate: resource_estimate.Estimate, held: int
) -> resource_estimate.Estimate:
    """The estimate for a machine that holds more than was expected."""
    mean = max(estimate.mean, held + max(128 * MIB, held // 4))
    return resource_estimate.Estimate(
        mean, estimate.spread, max(mean, estimate.peak)
    )


def pooled_growth(claims: Iterable[Remaining], k: float) -> int:
    claims = list(claims)
    mean = math.fsum(c.mean for c in claims)
    margin = resource_estimate.pool_margin((c.spread**2 for c in claims), k)
    return min(sum(c.capacity for c in claims), math.ceil(mean + margin))


def room(
    floor: int,
    new: list[tuple[Path, int]],
    running: list[tuple[Path, int, list[Path]]],
    watch: Iterable[Path] = (),
    statvfs: Callable[[str], Any] | None = None,
    device: Callable[[Path], int | None] = device_of,
    *,
    guard: int = 0,
    claims: Iterable[DiskClaim] = (),
    freed: Iterable[tuple[Path, list[Path]]] = (),
) -> Room:
    """Whether a new machine fits: *new* is what it will write, per
    directory; *running* what each running machine is expected to hold
    in a directory and the files it holds there now.  Each filesystem
    must keep *floor* free after the new machine's growth and what the
    running ones still owe (expected less allocated).  *watch* names
    more directories to measure.  A filesystem that cannot be measured
    is not counted: the check never holds a queue on a guess."""
    fss: dict[int | Path, Fs] = {}
    need: dict[int, int] = {}

    def fs_for(d: Path) -> Fs | None:
        key: int | Path = device(d) or d
        if key not in fss:
            try:
                free = free_bytes(_existing(d), statvfs)
            except OSError:
                return None
            fss[key] = Fs(d, free)
        f = fss[key]
        if d not in f.paths:
            f.paths.append(d)
        return f

    # A file listed twice (a failover pair's shared disks) is
    # subtracted once.
    counted: set[Path] = set()
    owed = []
    for d, grow, files in running:
        mine = set(files) - counted
        counted.update(mine)
        owed.append((d, max(0, grow - allocated(mine))))
    pooled: dict[int, dict[str, Remaining]] = {}
    incoming: dict[int, dict[str, Remaining]] = {}
    claimed = []
    for claim in claims:
        mine = set(claim.files or ()) - counted
        counted.update(mine)
        claimed.append((claim, allocated(mine)))
    credits = []
    released: set[Path] = set()
    for path, files in freed:
        mine = set(files) - released
        released.update(mine)
        credits.append((path, allocated(mine)))
    # Sample free space after the allocations used to discount growth.
    for d in watch:
        fs_for(d)
    for path, amount in credits:
        f = fs_for(path)
        if f is not None:
            f.free += amount
    for d, amount in owed:
        f = fs_for(d)
        if f is not None:
            f.owed += amount
    for d, grow in new:
        f = fs_for(d)
        if f is not None:
            need[id(f)] = need.get(id(f), 0) + grow
    for claim, held in claimed:
        f = fs_for(claim.path)
        if f is not None:
            group = incoming if claim.files is None else pooled
            machine = group.setdefault(id(f), {}).setdefault(
                claim.machine, Remaining()
            )
            machine.add(claim.estimate, claim.capacity, held)
    if pooled or incoming:
        k = packing_k()
        for f in fss.values():
            key = id(f)
            live = list(pooled.get(key, {}).values())
            total = [*live, *incoming.get(key, {}).values()]
            growth = pooled_growth(live, k)
            f.owed += growth
            need[key] = need.get(key, 0) + pooled_growth(total, k) - growth
    filesystems = list(fss.values())
    low = [f for f in filesystems if f.free < floor]
    short = []
    for f in filesystems:
        want = floor + guard + f.owed + need.get(id(f), 0)
        if f.free < want:
            parts = [f"floor {fmt(floor)}"]
            if guard:
                parts.append(f"guard {fmt(guard)}")
            if f.owed:
                parts.append(f"running machines' growth {fmt(f.owed)}")
            if need.get(id(f)):
                parts.append(f"the new one's {fmt(need[id(f)])}")
            short.append(
                f"{f.path}: {fmt(f.free)} free, wants {fmt(want)} "
                f"({', '.join(parts)})"
            )
    return Room(
        ok=not short,
        floor=floor,
        filesystems=filesystems,
        need={str(f.path): need.get(id(f), 0) for f in filesystems},
        low=low,
        reason="; ".join(short),
        guard=guard,
    )
