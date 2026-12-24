"""What a WHPX VM's record holds beyond a native one's."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .vm_state import VMInfo


# Where a guest NIC dials its Windows switch, which is on the VM bridge.
SWITCH_SOCKET = re.compile(rb"/switch-(\d+)/s")


def qemu_argv(argv: list[bytes]) -> list[bytes]:
    """The arguments of a Windows QEMU, without the WSL launcher that
    its Linux process shows first: ``/init PATH ARGV0 ...``."""
    return argv[2:] if argv[0] == b"/init" and len(argv) > 2 else argv


@dataclass(frozen=True)
class State:
    store: str = ""
    qmp_port: int = 0
    # The Windows process id; the VM's ``pid`` is its WSL-side stub.
    windows_pid: int = 0
    # The credentials directory of the monitors, beside the QMP socket.
    qmp_tls: str = ""
    shm_client: str = ""
    shm_pipe: str = ""


# The launch state by its .info keys in lower case, as the manifests of
# older memory snapshots name it. The store is not launch state.
LAUNCH_FIELDS = frozenset(
    {
        "backend_qmp_port",
        "backend_pid",
        "backend_qmp_tls",
        "whpx_shm_client",
        "whpx_shm_pipe",
    }
)


def load(vals: dict[str, str]) -> State:
    """The state in a record's keys. ValueError when one is damaged."""
    return State(
        store=vals.get("BACKEND_STORE", ""),
        qmp_port=int(vals.get("BACKEND_QMP_PORT", "") or 0),
        windows_pid=int(vals.get("BACKEND_PID", "") or 0),
        qmp_tls=vals.get("BACKEND_QMP_TLS", ""),
        shm_client=vals.get("WHPX_SHM_CLIENT", ""),
        shm_pipe=vals.get("WHPX_SHM_PIPE", ""),
    )


def dump(state: State) -> str:
    """The lines of a saved record."""
    return (
        f"BACKEND_STORE={state.store}\n"
        f"BACKEND_QMP_PORT={state.qmp_port or ''}\n"
        f"BACKEND_PID={state.windows_pid}\n"
        f"BACKEND_QMP_TLS={state.qmp_tls}\n"
        f"WHPX_SHM_CLIENT={state.shm_client}\n"
        f"WHPX_SHM_PIPE={state.shm_pipe}\n"
    )


def overlays_of(vm: VMInfo) -> Path:
    if vm.backend_state.store:
        return Path(vm.backend_state.store) / "overlays"
    from . import whpx

    return whpx.overlays()


def record_launch(
    vm: VMInfo,
    pid: int,
    epoch: int,
    *,
    windows_pid: int,
    qmp_port: int,
    shm_client: str = "",
    shm_pipe: str = "",
) -> None:
    """Publish a started QEMU in one write of the record."""
    state = replace(
        vm.backend_state,
        store=str(vm.overlay_path.parent.parent),
        qmp_port=qmp_port,
        windows_pid=windows_pid,
        shm_client=shm_client,
        shm_pipe=shm_pipe,
    )
    vm._update_fields(
        {
            "PID": pid,
            "BACKEND_PID": windows_pid,
            "LAST_BOOT": epoch,
            "BACKEND_STORE": state.store,
            "BACKEND_QMP_PORT": qmp_port,
            "BACKEND_QMP_TLS": state.qmp_tls,
            "WHPX_SHM_CLIENT": shm_client,
            "WHPX_SHM_PIPE": shm_pipe,
        }
    )
    vm.pid = pid
    vm.last_boot = epoch
    vm.backend_state = state
