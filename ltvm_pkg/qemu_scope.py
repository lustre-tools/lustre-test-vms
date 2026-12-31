"""The systemd scope a guest's QEMU runs in, and the cgroup that is.

An unprivileged QEMU gets a user scope of its own, so it outlives the
command, service or tool scope that started it, and GUEST_SLICE's limits
bound it rather than the caller's.
"""

from __future__ import annotations

import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import host_nics, rootless
from .vm_state import VMInfo

GUEST_SLICE = "ltvm-guests.slice"
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
_LINGER_DIR = Path("/var/lib/systemd/linger")
_SCOPE_REFUSALS = (
    "Failed to connect to bus",
    "Failed to connect to user scope bus",
    "Failed to start transient scope unit",
)


def _manager_outlives_login(uid: int) -> bool:
    """Will ``user@UID.service`` outlive the caller's login?

    It stops at logout unless the user lingers, while a login's session
    scope survives it.  A caller already running under it is tied to it
    anyway.
    """
    try:
        cgroup = _PROC_SELF_CGROUP.read_text()
    except OSError:
        cgroup = ""
    for line in cgroup.splitlines():
        if line.startswith("0::"):
            if f"user@{uid}.service" in line[3:].split("/"):
                return True
            break
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        user = None
    if user is not None:
        return (_LINGER_DIR / user).exists()
    if not shutil.which("loginctl"):
        return False
    try:
        r = subprocess.run(
            ["loginctl", "show-user", str(uid), "-p", "Linger", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.strip() == "yes"


def _guest_cgroup(vm: VMInfo) -> str | None:
    """The cgroup a launched guest's QEMU will live in, when not ltvm's own.

    A guest that gets a user scope of its own (``_guest_scope``) leaves the
    caller's cgroup, so a memory.max on that -- a tool's transient scope, a
    service -- does not bound it, and GUEST_SLICE does.
    ``None`` means the caller's cgroup, as for a root QEMU.
    """
    if os.geteuid() == 0 or any(host_nics.needs_root(n) for n in vm.nics):
        return None
    if not _guest_scope(vm) or not rootless.readiness().ok:
        return None
    uid = os.geteuid()
    # systemd puts a-b.slice inside a.slice.
    parts = GUEST_SLICE.removesuffix(".slice").split("-")
    nested = "/".join(
        "-".join(parts[: i + 1]) + ".slice" for i in range(len(parts))
    )
    return f"/user.slice/user-{uid}.slice/user@{uid}.service/{nested}"


def _guest_scope(vm: VMInfo) -> list[str]:
    """A ``systemd-run`` prefix that gives an unprivileged QEMU a scope of its own.

    QEMU daemonizes but keeps its caller's cgroup, so a guest started from a
    service, or from a tool in a transient scope, dies when that unit is
    stopped or killed.  In a user scope of its own it belongs to no caller.
    ``[]`` where there is no user manager to ask, where the manager stops at
    logout, or ``LTVM_GUEST_SCOPE=0``.
    """
    if os.environ.get("LTVM_GUEST_SCOPE", "1") == "0" or os.geteuid() == 0:
        return []
    # Through a variable: mypy evaluates a sys.platform test, so on a Mac
    # the rest of the function would be "unreachable".
    linux = sys.platform.startswith("linux")
    if not linux or not shutil.which("systemd-run"):
        return []
    if not (
        os.environ.get("XDG_RUNTIME_DIR")
        or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    ):
        return []
    if not _manager_outlives_login(os.geteuid()):
        return []
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", vm.name)
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit=ltvm-{name}-{int(time.time())}-{secrets.token_hex(4)}.scope",
        f"--slice={GUEST_SLICE}",
        f"--description=ltvm guest {vm.name}",
        "--",
    ]


def _scope_refused(log_path: Path, offset: int) -> bool:
    """Did systemd-run fail to make the scope, rather than QEMU fail to start?"""
    try:
        with open(log_path, "rb") as log:
            log.seek(offset)
            text = log.read().decode(errors="replace")
    except OSError:
        return False
    return any(refusal in text for refusal in _SCOPE_REFUSALS)
