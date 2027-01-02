"""Per-user storage for mounted templates, guarded across queue runners."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import stat
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import IO

from . import disk_floor, vm_fork, vm_state
from .vm_state import VMInfo, VMNotFound

_KEY = re.compile(r"[0-9a-f]{64}")


@dataclass
class Unused:
    """A template no queue has forked for a while."""

    path: Path
    age_days: float
    bytes: int


class Cache:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (
            root
            or (vm_state.OVERLAYS / f".fork-cache-{os.geteuid()}").resolve()
        )

    @cached_property
    def limit(self) -> int:
        if setting := os.environ.get("LTVM_FORK_CACHE_LIMIT"):
            return disk_floor.parse_size(setting)
        return min(
            128 * disk_floor.GIB, shutil.disk_usage(self.root).total // 4
        )

    def lock_path(self, key: str) -> Path:
        return self.root / f".{key}.lock"

    def lock(self, key: str, mode: int) -> IO[str] | None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = self.lock_path(key).open("a")
        try:
            fcntl.flock(f, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            return None
        except BaseException:
            f.close()
            raise
        return f

    @contextlib.contextmanager
    def build(self, key: str) -> Iterator[bool]:
        f = self.lock(key, fcntl.LOCK_EX)
        try:
            yield f is not None
        finally:
            if f is not None:
                f.close()

    def borrow(self, key: str) -> tuple[vm_fork.Template, IO[str]] | None:
        # The lease covers the interval before QEMU's .info records exist.
        if not (self.root / key / vm_fork.MANIFEST).is_file():
            return None
        lease = self.lock(key, fcntl.LOCK_SH)
        if lease is None:
            return None
        try:
            template = vm_fork.Template.load(self.root / key)
            if vm_fork.template_id(template.key) != key:
                raise ValueError(
                    "template manifest does not match its directory"
                )
            os.utime(template.path)
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            lease.close()
            return None
        except BaseException:
            lease.close()
            raise
        return template, lease

    def entries(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        entries = []
        for path in self.root.iterdir():
            if _KEY.fullmatch(path.name) and path.is_dir():
                with contextlib.suppress(FileNotFoundError):
                    entries.append((path.stat().st_mtime_ns, path))
        return [path for _, path in sorted(entries)]

    def allocated_files(self, entries: Iterable[Path]) -> list[Path]:
        seen: dict[tuple[int, int], tuple[int, list[Path]]] = {}
        paths = (p for entry in entries for p in entry.rglob("*"))
        bases = (
            p for p in (self.root / "bases").glob("*") if _KEY.fullmatch(p.name)
        )
        for path in (*paths, *bases):
            with contextlib.suppress(FileNotFoundError):
                st = path.lstat()
                if stat.S_ISREG(st.st_mode):
                    seen.setdefault((st.st_dev, st.st_ino), (st.st_nlink, []))[
                        1
                    ].append(path)
        # A link outside these entries still owns the blocks.
        return [
            paths[0] for links, paths in seen.values() if links == len(paths)
        ]

    def reclaimable(self) -> list[Path]:
        idle = []
        for path in self.entries():
            with self.build(path.name) as locked:
                if not locked:
                    continue
            if not self._in_use(path):
                idle.append(path)
        return self.allocated_files(idle)

    def trim(self, *, extra: int = 0, reclaim: int = 0) -> int:
        entries = self.entries()
        if not entries:
            return 0
        used = disk_floor.allocated(self.allocated_files(entries))
        need = max(reclaim, used + extra - self.limit)
        freed = 0
        for path in entries:
            if freed >= need:
                break
            with self.build(path.name) as locked:
                if not locked or self._in_use(path):
                    continue
                freed += disk_floor.allocated(self.allocated_files([path]))
                with contextlib.suppress(FileNotFoundError):
                    shutil.rmtree(path)
                vm_fork.expire_bases(self.root)
        return freed

    def unused(self, days: float) -> list[Unused]:
        """The templates, half-built ones included, that nothing has
        borrowed for *days* and no VM or running build holds."""
        found: list[Unused] = []
        if not self.root.is_dir():
            return found
        size = disk_floor.allocated(self.allocated_files([]))
        for path in sorted(self.root.iterdir()):
            age = self._unused_days(path, days)
            if age is None:
                continue
            with self.build(self._key(path)) as locked:
                if not locked or self._in_use(path):
                    continue
            # A base image two of them share counts once, with the last.
            found.append(Unused(path, age, 0))
            total = disk_floor.allocated(
                self.allocated_files(u.path for u in found)
            )
            found[-1].bytes = total - size
            size = total
        return found

    def remove_unused(self, path: Path, days: float) -> str:
        """Remove what unused() found, or say why it stays."""
        with self.build(self._key(path)) as locked:
            if (
                not locked
                or self._unused_days(path, days) is None
                or self._in_use(path)
            ):
                return "something has started to use it"
            shutil.rmtree(path)
        vm_fork.expire_bases(self.root)
        return ""

    @staticmethod
    def _key(path: Path) -> str:
        name = path.name
        return name.split("-")[1] if name.startswith(".new-") else name

    def _unused_days(self, path: Path, days: float) -> float | None:
        if not _KEY.fullmatch(self._key(path)) or not path.is_dir():
            return None
        try:
            # borrow() touches the directory each time.
            age = (time.time() - path.stat().st_mtime) / 86400
        except FileNotFoundError:
            return None
        return age if age >= days else None

    def ages(self) -> list[float]:
        """Seconds since the last use of each template, half-built ones
        included."""
        if not self.root.is_dir():
            return []
        days = (self._unused_days(path, 0) for path in self.root.iterdir())
        return [d * 86400 for d in days if d is not None]

    def expire(self) -> None:
        if not self.root.is_dir():
            return
        stages: dict[str, str] = {}
        for path in self.root.iterdir():
            key = path.name
            partial = key.startswith(".new-")
            if partial:
                key = key.split("-")[1]
            if not _KEY.fullmatch(key) or not path.is_dir():
                continue
            with self.build(key) as locked:
                if (
                    locked
                    and not self._in_use(path)
                    and (partial or self._stale(path, stages))
                ):
                    shutil.rmtree(path, ignore_errors=False)
        vm_fork.expire_bases(self.root)
        self.trim()

    @staticmethod
    def _in_use(path: Path) -> bool:
        # A stopped queue's surviving workers still hold their templates.
        for name in VMInfo.all_names():
            try:
                vm = VMInfo.load(name)
            except VMNotFound:
                continue
            except (OSError, ValueError):
                return True
            if vm.fork_ram and Path(vm.fork_ram).is_relative_to(path):
                return True
        return False

    @staticmethod
    def _stale(path: Path, stages: dict[str, str]) -> bool:
        try:
            key = vm_fork.Template.load(path).key
            if vm_fork.host_changed(key["host"]):
                return True
            for name in ("qemu", "kernel", "image"):
                if vm_fork.file_id(Path(key[name][0])) != key[name]:
                    return True
            if stage := key["staging"]:
                location, expected = stage
                if location not in stages:
                    p = Path(location)
                    stages[location] = (
                        vm_fork.staging_id(p) if p.is_dir() else ""
                    )
                return str(expected) != stages[location]
        except (KeyError, TypeError, ValueError, OSError):
            return True
        return False
