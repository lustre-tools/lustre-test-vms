"""Link faults on a WHPX guest, whose shmrdmad runs on Windows.

shmlink reaches a native daemon over a Unix socket. The Windows one
answers on a named pipe, through the client that came with its QEMU.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import whpx
from .shmlink import Link, LinkError, control_socket
from .vm_state import VMInfo


@dataclass(frozen=True)
class WindowsControl:
    exe: Path
    pipe: str


def control(vm: VMInfo, sock: str) -> WindowsControl:
    """The daemon behind *sock*, or the VM's own when that is empty."""
    state = vm.backend_state
    if not state.shm_client:
        raise LinkError(
            f"{vm.name}: restart with a WHPX QEMU bundle with shmrdma-control"
        )
    pipe = whpx.shmrdma_pipe(sock) if sock else state.shm_pipe
    if not pipe:
        raise LinkError(f"{vm.name}: Windows shmrdmad pipe is missing")
    return WindowsControl(Path(state.shm_client), pipe)


def request(ctl: WindowsControl, line: str, timeout: float) -> list[str]:
    try:
        reply = whpx.shmrdma_request(ctl.exe, ctl.pipe, line, timeout)
    except whpx.WhpxError as exc:
        raise LinkError(str(exc)) from exc
    lines = reply.splitlines()
    if not lines or lines[-1] != "ok":
        why = next((x for x in lines if x.startswith("error:")), None)
        raise LinkError(f"shmrdmad: {why or 'no reply'}")
    return lines[:-1]


def set_carrier(vm: VMInfo, link: Link, up: bool) -> None:
    from .vm_commands import qmp_execute

    control_socket(vm, link)
    try:
        qmp_execute(
            vm.socket_path,
            "qom-set",
            {
                "path": f"/machine/peripheral/shmnet{int(link.nic[3:])}",
                "property": "link-up",
                "value": up,
            },
        )
    except (OSError, RuntimeError) as e:
        raise LinkError(f"{vm.name}: QMP set_link {link.netdev}: {e}") from None
