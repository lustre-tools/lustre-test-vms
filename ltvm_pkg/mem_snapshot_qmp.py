"""QMP operations for memory snapshots of paused QEMU guests."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from pathlib import Path
from threading import Thread
from typing import Any

from . import net_hold
from .vm_state import VMInfo

Qmp = Callable[[VMInfo, str, dict[str, Any] | None, float], Any]

ROOT_DEVICE = "rootfs"
_QMP_TIMEOUT = 5.0
_CANCEL_WAIT = 30.0
_MAX_BANDWIDTH = 10 * 1024**3
_MULTIFD_CHANNELS = 4


def default_qmp(
    vm: VMInfo,
    command: str,
    arguments: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> Any:
    from .vm_commands import qmp_execute

    return qmp_execute(vm.socket_path, command, arguments, timeout)


class SnapshotQmpError(RuntimeError):
    def __init__(self, failures: dict[str, str]) -> None:
        self.failures = failures
        self.resume_failed = False
        super().__init__(
            "\n".join(f"{vm}: {error}" for vm, error in failures.items())
        )


def root_snapshot_name(tag: str) -> str:
    return f"ltvm-mem.{tag}"


def run_parallel(
    vms: Iterable[VMInfo],
    fn: Callable[[VMInfo], object],
    *,
    timeout: float | None = None,
) -> dict[str, BaseException | None]:
    """Run one operation per node. A wait timeout leaves pending work running."""
    completed: dict[str, BaseException | None] = {}

    def run(vm: VMInfo) -> None:
        try:
            fn(vm)
        except BaseException as error:
            completed[vm.name] = error
        else:
            completed[vm.name] = None

    threads = {vm.name: Thread(target=run, args=(vm,)) for vm in vms}
    deadline = None if timeout is None else time.monotonic() + timeout
    for thread in threads.values():
        thread.start()

    results: dict[str, BaseException | None] = {}
    for name, thread in threads.items():
        remaining = (
            None if deadline is None else max(0, deadline - time.monotonic())
        )
        thread.join(remaining)
        if thread.is_alive():
            results[name] = TimeoutError("timed out waiting for node operation")
        else:
            results[name] = completed[name]
    return results


def _failures(results: dict[str, BaseException | None]) -> dict[str, str]:
    return {
        name: str(error) or type(error).__name__
        for name, error in results.items()
        if error is not None
    }


def _runner(vm: VMInfo, qmp: Qmp) -> net_hold.Run:
    return lambda command, arguments: qmp(vm, command, arguments, _QMP_TIMEOUT)


def pause(vm: VMInfo, *, qmp: Qmp = default_qmp) -> None:
    """QMP stop, with the host's network kept going (net_hold)."""
    net_hold.take(vm, _runner(vm, qmp))
    qmp(vm, "stop", None, _QMP_TIMEOUT)


def resume(vm: VMInfo, *, qmp: Qmp = default_qmp) -> None:
    """QMP cont, and the network back to the guest."""
    qmp(vm, "cont", None, _QMP_TIMEOUT)
    net_hold.release(vm, _runner(vm, qmp))


def pause_all(vms: Iterable[VMInfo], *, qmp: Qmp = default_qmp) -> None:
    """Pause all nodes, resuming every one if any stop fails.

    A stop whose reply was lost may still have paused its node, and cont
    on a running node does nothing, so all of them are resumed.
    """
    nodes = list(vms)
    failures = _failures(run_parallel(nodes, lambda vm: pause(vm, qmp=qmp)))
    if failures:
        resume_failed = False
        try:
            resume_all(nodes, qmp=qmp)
        except SnapshotQmpError as error:
            resume_failed = True
            failures.update(
                (name, f"resume after failed pause: {detail}")
                for name, detail in error.failures.items()
            )
        failure = SnapshotQmpError(failures)
        failure.resume_failed = resume_failed
        raise failure


def resume_all(vms: Iterable[VMInfo], *, qmp: Qmp = default_qmp) -> None:
    """Attempt to resume every node before reporting failures."""
    failures = _failures(run_parallel(vms, lambda vm: resume(vm, qmp=qmp)))
    if failures:
        raise SnapshotQmpError(failures)


def root_snapshot_create(
    vm: VMInfo, tag: str, *, qmp: Qmp = default_qmp, timeout: float = 60.0
) -> None:
    qmp(
        vm,
        "blockdev-snapshot-internal-sync",
        {"device": ROOT_DEVICE, "name": root_snapshot_name(tag)},
        timeout,
    )


def root_snapshot_delete(
    vm: VMInfo, tag: str, *, qmp: Qmp = default_qmp, timeout: float = 60.0
) -> None:
    name = root_snapshot_name(tag)
    try:
        qmp(
            vm,
            "blockdev-snapshot-delete-internal-sync",
            {"device": ROOT_DEVICE, "name": name},
            timeout,
        )
    except RuntimeError as error:
        missing = f"Snapshot with id 'null' and name '{name}' does not exist"
        if str(error) != f"{missing} on device '{ROOT_DEVICE}'":
            raise


def mapped_ram_supported(vm: VMInfo, *, qmp: Qmp = default_qmp) -> bool:
    if vm.backend:
        return False
    capabilities = qmp(vm, "query-migrate-capabilities", None, _QMP_TIMEOUT)
    return any(cap["capability"] == "mapped-ram" for cap in capabilities)


def migration_blockers(vm: VMInfo, *, qmp: Qmp = default_qmp) -> list[str]:
    """Why QEMU would refuse to save *vm*, in its own words."""
    migration = qmp(vm, "query-migrate", None, _QMP_TIMEOUT)
    return list(dict.fromkeys(migration.get("blocked-reasons") or []))


def _configure_migration(
    vm: VMInfo, mapped_ram: bool, qmp: Qmp, *, saving: bool
) -> None:
    parameters = {}
    if saving:
        parameters["max-bandwidth"] = _MAX_BANDWIDTH
    if mapped_ram:
        parameters["multifd-channels"] = _MULTIFD_CHANNELS
    if parameters:
        qmp(vm, "migrate-set-parameters", parameters, _QMP_TIMEOUT)

    capabilities = [{"capability": "multifd", "state": mapped_ram}]
    if mapped_ram or mapped_ram_supported(vm, qmp=qmp):
        capabilities.append({"capability": "mapped-ram", "state": mapped_ram})
    qmp(
        vm,
        "migrate-set-capabilities",
        {"capabilities": capabilities},
        _QMP_TIMEOUT,
    )


def _deadline_qmp(
    qmp: Qmp, deadline: float, clock: Callable[[], float], operation: str
) -> Qmp:
    def execute(
        vm: VMInfo,
        command: str,
        arguments: dict[str, Any] | None,
        timeout: float,
    ) -> Any:
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError(f"{operation} timed out")
        try:
            return qmp(vm, command, arguments, min(timeout, remaining))
        except TimeoutError as error:
            raise TimeoutError(
                f"{operation} timed out during {command}"
            ) from error

    return execute


def _file_args(vm: VMInfo, path: Path) -> dict[str, Any]:
    if vm.backend:
        from . import whpx_snapshot

        return whpx_snapshot.file_args(path)
    return {"uri": f"file:{path.absolute()}"}


def save_ram(
    vm: VMInfo,
    path: Path,
    *,
    mapped_ram: bool,
    timeout: float,
    qmp: Qmp = default_qmp,
    poll: float = 0.05,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Save a paused node. The caller resumes it from postmigrate."""
    deadline = clock() + timeout
    execute = _deadline_qmp(qmp, deadline, clock, "RAM save")
    _configure_migration(vm, mapped_ram, execute, saving=True)
    try:
        execute(vm, "migrate", _file_args(vm, path), timeout)
        while True:
            migration = execute(vm, "query-migrate", None, timeout)
            status = migration["status"]
            if status == "completed":
                break
            if status in ("failed", "cancelled"):
                reason = migration.get("error-desc")
                detail = f": {reason}" if reason else ""
                raise RuntimeError(f"RAM save {status}{detail}")
            sleep(min(poll, max(0, deadline - clock())))
    except TimeoutError as error:
        try:
            qmp(vm, "migrate_cancel", None, _QMP_TIMEOUT)
        except (OSError, RuntimeError) as cancel_error:
            raise TimeoutError(
                f"{error} (migrate_cancel failed: {cancel_error})"
            ) from error
        # Resuming while the migration still runs is refused, so wait
        # for the cancel to finish.
        settle = clock() + _CANCEL_WAIT
        while clock() < settle:
            try:
                status = qmp(vm, "query-migrate", None, _QMP_TIMEOUT)["status"]
            except (OSError, RuntimeError, KeyError, TypeError):
                break
            if status not in ("setup", "active", "cancelling", "device"):
                break
            sleep(poll)
        raise
    return path.stat().st_size


def load_ram(
    vm: VMInfo,
    path: Path,
    *,
    mapped_ram: bool,
    timeout: float,
    alive: Callable[[], bool],
    qmp: Qmp = default_qmp,
    poll: float = 0.05,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Load a node launched with -S -incoming defer and leave it paused."""
    deadline = clock() + timeout
    execute = _deadline_qmp(qmp, deadline, clock, "RAM load")
    exited = f"QEMU exited while loading RAM from {path}"
    if not alive():
        raise RuntimeError(exited)
    try:
        _configure_migration(vm, mapped_ram, execute, saving=False)
        execute(vm, "migrate-incoming", _file_args(vm, path), timeout)
    except (OSError, RuntimeError) as error:
        if not alive():
            raise RuntimeError(exited) from error
        raise

    while alive():
        try:
            status = execute(vm, "query-status", None, timeout)["status"]
        except (OSError, RuntimeError) as error:
            # A failed incoming migration can drop QMP before the process exits.
            if not alive():
                raise RuntimeError(exited) from error
            disconnected = isinstance(
                error, (ConnectionError, FileNotFoundError)
            )
            socket_closed = str(error).startswith("QMP socket closed")
            if not (disconnected or socket_closed):
                raise
        else:
            if status == "paused":
                return
            if status != "inmigrate":
                raise RuntimeError(
                    f"RAM load left QEMU in unexpected state {status!r}"
                )
        sleep(min(poll, max(0, deadline - clock())))
    raise RuntimeError(exited)


def save_all(
    vms: Iterable[VMInfo],
    paths: dict[str, Path],
    *,
    mapped_ram: bool,
    timeout: float,
    qmp: Qmp = default_qmp,
) -> dict[str, int]:
    sizes: dict[str, int] = {}

    def save(vm: VMInfo) -> None:
        sizes[vm.name] = save_ram(
            vm, paths[vm.name], mapped_ram=mapped_ram, timeout=timeout, qmp=qmp
        )

    results = run_parallel(vms, save)
    failures = _failures(results)
    if failures:
        raise SnapshotQmpError(failures)
    return {name: sizes[name] for name in results}


def load_all(
    vms: Iterable[VMInfo],
    paths: dict[str, Path],
    *,
    mapped_ram: bool,
    timeout: float,
    alive: Callable[[VMInfo], bool],
    qmp: Qmp = default_qmp,
) -> None:
    def load(vm: VMInfo) -> None:
        load_ram(
            vm,
            paths[vm.name],
            mapped_ram=mapped_ram,
            timeout=timeout,
            alive=lambda: alive(vm),
            qmp=qmp,
        )

    failures = _failures(run_parallel(vms, load))
    if failures:
        raise SnapshotQmpError(failures)
