"""WHPX in `ltvm list`, `ltvm doctor` and `ltvm target prune`."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import qemu_run, whpx, whpx_qmp
from .vm_state import VMInfo

if TYPE_CHECKING:
    from .cli.clean import _Candidate


class Totals:
    """The WHPX guests of `ltvm list`, whose memory is Windows'."""

    def __init__(self) -> None:
        self.vms = 0
        self.running = 0
        self.mem = 0
        self.rss = 0
        self.measured = 0

    def add(self, vm: VMInfo, rss: int | None, *, running: bool) -> None:
        if not vm.backend:
            return
        self.vms += 1
        if running:
            self.running += 1
            self.mem += vm.mem
            self.rss += rss or 0
            self.measured += int(rss is not None)

    def as_json(self) -> dict[str, Any]:
        if not self.vms:
            return {}
        out: dict[str, int | None] = {
            "running": self.running,
            "guest_mem_mb": self.mem,
            "guest_working_set_mb": self.rss if self.measured else None,
            "guest_working_sets_counted": self.measured,
        }
        if (host := whpx.windows_memory()) is not None:
            out.update(
                commit_used_mb=host.commit_limit_mb - host.commit_free_mb,
                commit_limit_mb=host.commit_limit_mb,
                ram_available_mb=host.ram_available_mb,
                ram_total_mb=host.ram_total_mb,
            )
        return {"windows": out}

    def print_line(self) -> None:
        if not self.vms:
            return
        line = f"Windows | WHPX guests: {self.mem}M configured"
        if self.measured:
            line += f", {self.rss}M working set"
            if self.measured != self.running:
                line += f" ({self.measured}/{self.running} measured)"
        host = whpx.windows_memory()
        if host is None:
            line += " | host memory unavailable"
        else:
            line += (
                f" | host commit: {host.commit_limit_mb - host.commit_free_mb}M/"
                f"{host.commit_limit_mb}M used"
                f" | RAM available: {host.ram_available_mb}M/"
                f"{host.ram_total_mb}M"
            )
        print(line + " | no page sharing")


def doctor(vms: list[VMInfo]) -> int:
    """A host that has whpx VMs, or makes them by default, can run them."""
    users = [vm.name for vm in vms if vm.backend]
    issues = _orphans({vm.name for vm in vms})
    if not users and not whpx.site_default():
        return issues
    problem = whpx.host_problem()
    if problem:
        who = f" ({', '.join(users[:3])})" if users else ""
        print(f"whpx backend{who}: {problem}")
        issues += 1
    print(
        "note: WSL users who share the Windows interop account can control "
        "each other's WHPX processes and Windows disks. Windows account "
        "permissions are the isolation boundary."
    )
    selected = whpx.qemu_dir()
    bundle_problem = None
    if not problem:
        if relay_problem := whpx.relay_build_problem():
            print(f"whpx backend: {relay_problem}")
            issues += 1
        if selected != whpx.bundled_qemu_dir() or selected.exists():
            bundle_problem = whpx.qemu_bundle_problem(selected)
        if bundle_problem:
            print(f"whpx backend: {bundle_problem}")
            issues += 1
        elif selected != whpx.bundled_qemu_dir():
            if tls_problem := whpx.qemu_tls_problem():
                print(f"whpx backend: {tls_problem}")
                issues += 1
    for vm in vms:
        if not vm.backend:
            continue
        if not problem and not bundle_problem:
            if launch_problem := whpx.vm_problem(vm):
                print(f"whpx backend ({vm.name}): {launch_problem}")
                issues += 1
        if not qemu_run.is_running(vm):
            continue
        if not vm.backend_state.qmp_tls:
            print(
                f"warning: {whpx.old_network(f'Old WHPX launch record for {vm.name}')}"
            )
            issues += 1
            continue
        try:
            missing = whpx_qmp.missing_credentials(
                vm.socket_path, vm.backend_state.qmp_tls
            )
        except (OSError, ValueError) as exc:
            print(f"warning: {vm.name} has invalid QMP credentials: {exc}")
            issues += 1
        else:
            if missing:
                print(
                    f"warning: {vm.name} has missing or unreadable QMP credentials "
                    f"({', '.join(missing)}). Stop and restart it to repair QMP."
                )
                issues += 1
    return issues


def _orphans(names: set[str]) -> int:
    """Disks in the whpx store that belong to no VM."""
    from .vm_commands import _DISK_IMAGE_SUFFIX

    try:
        files = sorted(whpx.overlays().iterdir())
    except OSError:
        return 0
    issues = 0
    for f in files:
        owner = re.sub(rf"{_DISK_IMAGE_SUFFIX}$", "", f.stem)
        if f.suffix in (".qcow2", ".img") and owner not in names:
            print(f"orphan whpx disk: {f} (no VM '{owner}'; remove it)")
            issues += 1
    return issues


def prune(
    *, apply: bool, older_than_days: float
) -> tuple[list[_Candidate], list[tuple[Path, str]]]:
    """The unused copies in the store, removed with *apply*, and the
    errors."""
    from .cli.clean import _Candidate

    try:
        copies = whpx.clean_store(apply=apply, older_than_days=older_than_days)
    except OSError as exc:
        return [], [(whpx.store(), str(exc))]
    return [
        _Candidate(
            "whpx",
            "x86_64",
            "whpx-store",
            entry.path,
            entry.bytes,
            "unused Windows store copy",
            entry.age_days,
        )
        for entry in copies
    ], [(entry.path, entry.error) for entry in copies if entry.error]
