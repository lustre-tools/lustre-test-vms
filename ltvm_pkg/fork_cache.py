"""Per-user storage for mounted templates, guarded across queue runners."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import IO

from . import vm_fork
from .vm_state import OVERLAYS, VMInfo, VMNotFound

_KEY = re.compile(r"[0-9a-f]{64}")


class Cache:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (OVERLAYS / f".fork-cache-{os.geteuid()}").resolve()

    def lock(self, key: str, mode: int) -> IO[str] | None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = (self.root / f".{key}.lock").open("a")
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
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            lease.close()
            return None
        except BaseException:
            lease.close()
            raise
        return template, lease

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
