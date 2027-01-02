"""What uses the images and kernels in the artifacts: the one answer for
every command that removes, replaces or moves any.

A VM's overlay holds only what the VM wrote, so without the image under
it the VM's root disk is lost, and without its kernel the VM does not
boot.  Nothing else in ltvm looks for the users of an artifact: each
such command calls :func:`scan`.  What counts:

- Every VM record on this host, whoever made the VM.  Forks and the
  nodes of a cluster have one each.
- A VM that is being started (launch_hold), as running.
- An overlay that no record goes with, as running when a QEMU runs on it.
- A template the suite queue forks VMs from, as running while a queue
  holds it.  Templates in another user's cache are left out: only that
  user can read it, and a queue makes a template again when it must.

A memory snapshot needs no entry of its own.  It restores only onto the
VM it was taken of, on the same image and kernel (mem_snapshot.config_of),
so that VM's record stands for it.  Nor do the records of VMs on other
hosts (vm_state.remote_dir) count: their artifacts are on those hosts.

Whatever this user may not look at counts against removal.  A record, an
overlay or a directory of them that cannot be read may name anything, so
nothing is removed while there is one.  A VM whose process or launch lock
is hidden counts as running.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import image_store, vm_state


@dataclass(frozen=True)
class Use:
    """One path in use: the IMAGE or the KERNEL of a record or a template,
    or the file an overlay is backed by."""

    vm: str
    running: bool
    what: str  # "IMAGE", "KERNEL" or "backing file"
    path: str
    overlay: Path | None = None
    # Size and mtime of a KERNEL: the VM boots that file, even when the
    # path holds another by now (kernel_store.check_kernel).
    ident: str = ""
    template: bool = False
    # Every directory and link that *path* leads through, and its file.
    places: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "places", tuple(_places(self.path)))

    @property
    def real(self) -> str:
        return self.places[-1]


@dataclass
class Users:
    uses: list[Use] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)

    def under(self, *roots: Path) -> list[Use]:
        """What is in use at or under *roots*.  A root that is a link
        stands for the link alone: who names where it leads, and not
        through it, can do without it."""
        at = {
            os.path.join(os.path.realpath(r.parent), r.name)
            for r in map(Path, map(os.path.abspath, roots))
        }
        return [u for u in self.uses if at.intersection(u.places)]

    def keeps(self, path: Path) -> bool:
        """Whether the file or directory *path* has to stay."""
        if self.unreadable or self.under(path):
            return True
        idents = {u.ident for u in self.uses if u.ident}
        try:
            return bool(idents) and image_store.image_identity(path) in idents
        except OSError:
            return False

    def refusal(self, *roots: Path, force: bool, forced: str) -> str | None:
        """Why what is under *roots* must stay where it is, or None.

        *force*: the user says to go ahead all the same, which holds for
        stopped VMs only.  *forced* tells what that would do to them.
        """
        if self.unreadable:
            return (
                "cannot tell which VMs use these artifacts, or whether one "
                "is running:\n"
                + "\n".join(f"  {u}" for u in self.unreadable)
                + "\nMake it readable, or destroy the VM it belongs to."
            )
        uses = self.under(*roots)
        running = sorted({u.vm for u in uses if u.running})
        if running:
            return (
                f"VMs that run on these artifacts, as far as can be told: "
                f"{', '.join(running)}.  "
                f"Stop them first (ltvm stop <vm>): nothing is moved or "
                f"removed under a running VM, whatever the options."
            )
        if not uses or force:
            return None
        return "\n".join(
            [
                f"VMs use these artifacts: "
                f"{', '.join(sorted({u.vm for u in uses}))}",
                *(f"  {u.vm}: {u.what} {u.path}" for u in uses),
                forced,
            ]
        )


def removal_refusal(
    *roots: Path, force: bool, flag: str = "--force"
) -> str | None:
    """:meth:`Users.refusal` as things are now, for a command that removes
    what is under *roots* and has the option *flag* to go ahead."""
    return scan().refusal(
        *roots,
        force=force,
        forced=f"Destroy the ones you no longer need (ltvm destroy <vm>).  "
        f"{flag} goes ahead all the same: these VMs can then never be "
        f"started again, and what is on their root disks is lost.  (A "
        f"template is only made again, by the next queue that needs it.)",
    )


def _places(path: str) -> Iterator[str]:
    at = "/"
    yield at
    todo = os.path.abspath(path).split("/")[::-1]
    links = 0
    while todo:
        part = todo.pop()
        if part in ("", "."):
            continue
        if part == "..":
            at = os.path.dirname(at)
            yield at
            continue
        here = os.path.join(at, part)
        yield here
        if links < 40 and os.path.islink(here):
            links += 1
            to = os.readlink(here)
            at = "/" if to.startswith("/") else at
            todo += to.split("/")[::-1]
        else:
            at = here


def scan() -> Users:
    """Every image and kernel in use on this host."""
    users = Users()
    names = _names(users, vm_state.SOCKETS, ".info")
    for name in names:
        try:
            _add_vm(users, name)
        except vm_state.VMNotFound:
            continue  # destroyed meanwhile
        except (OSError, ValueError) as e:
            users.unreadable.append(f"the record of VM {name}: {e}")
    for name in _names(users, vm_state.OVERLAYS, ".qcow2"):
        if name not in names:
            vm = vm_state.VMInfo(name=name, ip="", pid=0)
            running = _starting(name) or _running(vm)
            _add_overlay(users, name, running, vm.overlay_path)
    users.uses += _templates()
    return users


def _names(users: Users, d: Path, suffix: str) -> list[str]:
    try:
        files = os.listdir(d)
    except FileNotFoundError:
        return []
    except OSError as e:
        users.unreadable.append(f"{d}: {e.strerror}")
        return []
    return sorted(f.removesuffix(suffix) for f in files if f.endswith(suffix))


def _starting(name: str) -> bool:
    from . import launch_hold

    return launch_hold.held(name, unknown=True)


def _running(vm: vm_state.VMInfo) -> bool:
    from . import processes

    try:
        return processes.may_be_running(vm)
    except Exception:  # noqa: BLE001
        return True


def _add_vm(users: Users, name: str) -> None:
    # Before the record is read: see launch_hold.
    starting = _starting(name)
    vm = record(name)
    running = starting or _running(vm)
    if vm.image:
        users.uses.append(Use(name, running, "IMAGE", vm.image))
    if vm.kernel:
        users.uses.append(
            Use(name, running, "KERNEL", vm.kernel, ident=vm.kernel_id)
        )
    _add_overlay(users, name, running, vm.overlay_path)


def record(name: str) -> vm_state.VMInfo:
    """VM *name*'s record, or as much as matters here of one that this
    ltvm cannot parse: a newer one's, with a NIC type it does not know."""
    try:
        return vm_state.VMInfo.load(name)
    except ValueError:
        text = (vm_state.SOCKETS / f"{name}.info").read_text()
    vals = dict(ln.split("=", 1) for ln in text.splitlines() if "=" in ln)
    return vm_state.VMInfo(
        name=name,
        ip="",
        pid=int(vals.get("PID") or 0),
        image=vals.get("IMAGE", ""),
        kernel=vals.get("KERNEL", ""),
        kernel_id=vals.get("KERNEL_ID", ""),
    )


def _add_overlay(users: Users, name: str, running: bool, path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return  # a VM still being created
    except OSError as e:
        users.unreadable.append(f"the overlay of VM {name}: {e}")
        return
    backing = image_store.overlay_backing_file(path)
    if backing is not None:
        users.uses.append(
            Use(name, running, "backing file", str(backing), path)
        )
    elif not image_store.has_no_backing(path):
        users.unreadable.append(
            f"the overlay of VM {name}: {path} does not say which image it "
            f"is backed by"
        )


def _templates() -> Iterator[Use]:
    from . import lockfiles
    from .fork_cache import Cache
    from .vm_fork import Template

    for root in sorted(vm_state.OVERLAYS.glob(".fork-cache-*")):
        cache = Cache(root)
        try:
            entries = cache.entries()
        except OSError:
            continue  # another user's
        for path in entries:
            # A queue that borrowed it holds the lock shared.
            held = lockfiles.is_locked(
                cache.lock_path(path.name), fcntl.LOCK_EX, unknown=True
            )
            try:
                key = Template.load(path).key
                files = {"IMAGE": key["image"][0], "KERNEL": key["kernel"][0]}
                if not held and not _usable(path.name, key):
                    continue
            except (OSError, KeyError, IndexError, TypeError, ValueError):
                continue  # no queue takes it (Cache.borrow)
            for what, file in files.items():
                yield Use(
                    f"suite-queue-template-{path.name[:12]}",
                    held,
                    what,
                    str(file),
                    template=True,
                )


def _usable(name: str, key: dict[str, Any]) -> bool:
    """Whether a queue can still take the template in the directory *name*,
    made of the files in *key*."""
    from .vm_fork import file_id, template_id

    return template_id(key) == name and all(
        file_id(Path(key[what][0])) == key[what] for what in ("image", "kernel")
    )
