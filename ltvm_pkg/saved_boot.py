"""Saved boots: a VM as it was right after it booted, kept so that the next
VMs of its kind start from it.

Such a VM skips the boot, in which a guest takes all of its memory for some
seconds, and shares what the saved one had in its RAM until it writes to it.

A kind is all that a guest got from ltvm and the host while it booted
(kind_of).  The directory of a saved boot is named for its kind, and holds
the RAM, the state of the devices and the root overlay that vm_fork's
freeze_node() leaves.  There is no Lustre in it: a deploy follows, as on any
VM.

take() gives a create the saved boot of each kind that it needs.  Where
there is none, the create saves the boot of its first VM of that kind.
`ltvm target fetch` and the builds of images and kernels save the one that
`ltvm create` uses by default (vm_create.save_default_boot), so that the
first create need not.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import IO, Any

from . import (
    disk_floor,
    disk_io,
    fork_cache,
    guest_reclaim,
    page_reporting,
    qemu_run,
    vm_fork,
    vm_state,
)
from .kernel_store import initramfs_for
from .vm_state import VMInfo

FORMAT = 1
MANIFEST = "boot.json"
#: Days that a saved boot is kept after a VM last started from it.
KEEP_DAYS = 7
#: What they may take up, or a tenth of the disk if that is less.
LIMIT = 32 * disk_floor.GIB
POLL_S = 0.2

# What the record of a VM has that is its own, or that its guest does not
# see, or that kind_of() has in another form.  A field that is missing here
# only makes more kinds than there are.
_NOT_KIND = frozenset(
    "name ip pid tap mac created last_boot last_deploy build_path "
    "setup_source kver base_image image image_id kernel kernel_id creator "
    "owner_id creation_id nic_ips nic_ip6s passthrough_drivers pin pin_cpus "
    "l3_bind l3_cpus shmrdma_kmod shm_sockets shm_daemon disk_dir mdt_disks "
    "ost_disks spare_disks no_ksm machine remote_host backend_state "
    "cluster_fork fork_ram fork_network fork_hostname fork_mb ssh_port "
    "command_port timewarp resumes lustre".split()
)


def _host() -> dict[str, Any]:
    """What a guest got from the host.  Without all of ltvm's code, or each
    update of ltvm would end the use of what was saved before it: the parts
    that matter are in kind_of()."""
    host = vm_fork.host_inputs()
    del host["code"]
    return host


def kind_of(vm: VMInfo) -> dict[str, Any]:
    """What a saved boot and *vm* must have in common."""
    qemu = qemu_run.qemu_binary_for_arch(vm.arch)
    accel = qemu_run.accel_options(vm, qemu)
    kernel = Path(vm.kernel)
    files = {
        "qemu": Path(qemu),
        "image": Path(vm.image),
        "kernel": kernel,
        "initrd": initramfs_for(kernel),
    }
    # As a fork boots, whose own name and addresses it gets later.
    guest = replace(vm, name="vm", ip="", mac="", tap="", cluster_fork=True)
    record = asdict(guest)
    return {
        "format": FORMAT,
        "host": _host(),
        "files": {
            what: vm_fork.file_id(path) for what, path in files.items() if path
        },
        "guest_script": vm_fork.guest_script_id(),
        "machine": [accel.machine, accel.cpu, *accel.args],
        "boot_args": qemu_run._boot_args(
            guest,
            qemu_run._clock_args(guest, forks=True),
            guest_reclaim.kernel_args(guest),
        ),
        "devices": [
            *page_reporting.qemu_args(guest),
            disk_io.device_options(guest),
        ],
        "disks": len(vm.disk_paths()),
        "vm": {k: v for k, v in record.items() if k not in _NOT_KIND},
    }


class Store(fork_cache.Cache):
    """This user's saved boots, in fork_cache's directories and locks."""

    def __init__(self, root: Path | None = None) -> None:
        uid = os.geteuid()
        path = root or vm_state.OVERLAYS / f".saved-boots-{uid}"
        # Others can write to the directory that it is in.
        with contextlib.suppress(FileNotFoundError):
            if path.lstat().st_uid != uid or path.stat().st_uid != uid:
                raise PermissionError(f"{path} belongs to another user")
        super().__init__(path.resolve())

    def has(self, key: str) -> bool:
        return (self.root / key / MANIFEST).is_file()

    def find(self, key: str) -> IO[str] | None:
        """The shared lock of the saved boot *key*, which keeps it there, or
        None if there is none."""
        if not self.has(key):
            return None
        lock = self.lock(key, fcntl.LOCK_SH)
        if lock is None:
            return None
        if not self.has(key):
            lock.close()
            return None
        os.utime(self.root / key)
        return lock

    def tidy(self) -> None:
        """Remove those that no new VM can start from, those that none has
        for KEEP_DAYS, and the oldest over the limit."""
        with contextlib.suppress(OSError):
            self.expire()
            for boot in self.unused(KEEP_DAYS):
                self.remove_unused(boot.path, KEEP_DAYS)

    @cached_property
    def limit(self) -> int:
        return min(LIMIT, shutil.disk_usage(self.root).total // 10)

    @staticmethod
    def _in_use(path: Path) -> bool:
        # A QEMU has the file of its RAM open, and its own root overlay.
        return False

    @staticmethod
    def _stale(path: Path, stages: dict[str, str]) -> bool:
        """Whether the host or a file it came from has changed.  One of
        another version of ltvm is only old (KEEP_DAYS)."""
        try:
            kind = json.loads((path / MANIFEST).read_text())
            return kind["host"] != json.loads(json.dumps(_host())) or any(
                vm_fork.file_id(Path(saved[0])) != saved
                for saved in kind["files"].values()
            )
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ):
            return True


@dataclass
class Boot:
    """The saved boot of a kind, or the place for one, and the VMs of a
    create that start from it.  *kind* is kind_of() them: a fetch may
    replace the files that it names while one of them boots."""

    key: str
    kind: dict[str, Any]
    vms: list[VMInfo]
    path: Path
    lock: IO[str]
    saved: bool

    def publish(self, store: Store) -> None:
        """Let other creates have what is in the directory now."""
        (self.path / MANIFEST).write_text(
            json.dumps(self.kind, indent=2) + "\n"
        )
        final = store.root / self.key
        if final.exists():
            shutil.rmtree(final)
        self.path.rename(final)
        self.path = final
        self.saved = True
        fcntl.flock(self.lock, fcntl.LOCK_SH)

    def discard(self) -> None:
        """Remove it, unless another create starts VMs from it now.  A QEMU
        that has its RAM keeps that."""
        self.saved = False
        with contextlib.suppress(BlockingIOError):
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            shutil.rmtree(self.path, ignore_errors=True)


@contextlib.contextmanager
def take(
    kinds: Mapping[str, list[VMInfo]], end: float
) -> Iterator[list[Boot] | None]:
    """The saved boot of each of *kinds*, or an empty directory where the
    caller is to save one and publish() it.

    While another create saves one of them, this is None until the time
    *end*, and the caller tries again.  From then on it is left out.
    """
    if not kinds:
        yield []
        return
    store = Store()
    with contextlib.ExitStack() as held:
        boots = []
        # In one order, or two creates could wait for each other.
        for key, vms in sorted(kinds.items()):
            try:
                boot = _take(store, key, vms)
            except OSError as e:
                print(f"No boot can be saved: {e}", file=sys.stderr)
                continue
            if boot is None:
                if time.monotonic() > end:
                    continue
                held.close()
                yield None
                return
            held.callback(boot.lock.close)
            if not boot.saved:
                # Once published it has another path.
                held.callback(shutil.rmtree, boot.path, ignore_errors=True)
            boots.append(boot)
        yield boots


def _take(store: Store, key: str, vms: list[VMInfo]) -> Boot | None:
    kind = kind_of(vms[0])
    while True:
        lock = store.find(key)
        if lock is not None:
            return Boot(key, kind, vms, store.root / key, lock, True)
        lock = store.lock(key, fcntl.LOCK_EX)
        if lock is not None:
            if store.has(key):  # since find() looked
                lock.close()
                continue
            # What a create that was killed has left.
            for half in store.root.glob(f".new-{key}-*"):
                shutil.rmtree(half, ignore_errors=True)
            path = tempfile.mkdtemp(prefix=f".new-{key}-", dir=store.root)
            return Boot(key, kind, vms, Path(path), lock, False)
        return None


def key_of(vm: VMInfo) -> str:
    return hashlib.sha256(
        json.dumps(kind_of(vm), sort_keys=True).encode()
    ).hexdigest()
