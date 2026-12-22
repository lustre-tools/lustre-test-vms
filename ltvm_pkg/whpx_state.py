"""What a WHPX VM's record holds beyond a native one's.

One line of the .info file, BACKEND_STATE, as JSON. A record from
before that line has one key per field, which load() still reads; the
next start writes the line, and it wins from then on.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .vm_state import VMInfo

KEY = "BACKEND_STATE"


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


_OLD_KEYS = {
    "store": "BACKEND_STORE",
    "qmp_port": "BACKEND_QMP_PORT",
    "windows_pid": "BACKEND_PID",
    "qmp_tls": "BACKEND_QMP_TLS",
    "shm_client": "WHPX_SHM_CLIENT",
    "shm_pipe": "WHPX_SHM_PIPE",
}

# Launch state that memory snapshots of older ltvms may name.
OLD_LAUNCH_FIELDS = frozenset(
    key.lower() for key in _OLD_KEYS.values() if key != "BACKEND_STORE"
)


def load(vals: dict[str, str]) -> State:
    """The state in a record's keys. ValueError when it is damaged."""
    text = vals.get(KEY, "")
    saved: Any = (
        json.loads(text)
        if text
        else {name: vals.get(key, "") for name, key in _OLD_KEYS.items()}
    )
    if not isinstance(saved, dict):
        raise ValueError(f"{KEY} is not a JSON object")
    return State(
        store=str(saved.get("store", "")),
        qmp_port=int(saved.get("qmp_port", 0) or 0),
        windows_pid=int(saved.get("windows_pid", 0) or 0),
        qmp_tls=str(saved.get("qmp_tls", "")),
        shm_client=str(saved.get("shm_client", "")),
        shm_pipe=str(saved.get("shm_pipe", "")),
    )


def dump(state: State) -> str:
    return "" if state == State() else json.dumps(asdict(state))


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
    vm._update_fields({"PID": pid, "LAST_BOOT": epoch, KEY: dump(state)})
    vm.pid = pid
    vm.last_boot = epoch
    vm.backend_state = state
