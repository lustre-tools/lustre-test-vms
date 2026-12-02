"""Subordinate uid and gid ranges for rootless podman (Linux).

Every build runs in a rootless podman container, whose images hold files
owned by more than one uid.  Unpacking them needs the user to own a
range of subordinate ids in /etc/subuid and /etc/subgid.  useradd
allocates one for a user it creates on most distros now, but a user
made before that, or by a tool that does not, has none, and podman then
fails on its first `podman load` or pull ("potentially insufficient
UIDs or GIDs available in user namespace") or, with a warning, maps a
single id and breaks later.

`ltvm install` gives the invoking user a range when they have none, and
`ltvm doctor` reports a user without one.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

SUBUID = Path("/etc/subuid")
SUBGID = Path("/etc/subgid")
# What useradd allocates by default (login.defs SUB_UID_MIN, SUB_UID_COUNT).
FIRST = 100000
COUNT = 65536


def _entries(path: Path) -> list[tuple[str, int, int]]:
    """(owner, start, count) for each line of a subid file."""
    try:
        text = path.read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        parts = line.strip().split(":")
        if len(parts) != 3 or line.lstrip().startswith("#"):
            continue
        try:
            out.append((parts[0], int(parts[1]), int(parts[2])))
        except ValueError:
            continue
    return out


def _in_file(path: Path, name: str, uid: int) -> bool:
    return any(
        owner in (name, str(uid)) and count > 0
        for owner, _start, count in _entries(path)
    )


def _getsubids(name: str, gids: bool) -> bool | None:
    """Ask shadow-utils, which also sees ranges from sssd or LDAP.

    None when getsubids is not installed or cannot answer.
    """
    exe = shutil.which("getsubids")
    if exe is None:
        return None
    try:
        r = subprocess.run(
            [exe, *(["-g"] if gids else []), name],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.returncode == 0 and bool(r.stdout.strip())


def missing(name: str, uid: int) -> list[str]:
    """Which of "subuid" and "subgid" the user has no range in."""
    out = []
    for label, path, gids in (
        ("subuid", SUBUID, False),
        ("subgid", SUBGID, True),
    ):
        if _in_file(path, name, uid):
            continue
        if _getsubids(name, gids):
            continue
        out.append(label)
    return out


def free_start() -> int:
    """A start no range in either file overlaps, aligned to COUNT."""
    end = FIRST
    for path in (SUBUID, SUBGID):
        for _owner, start, count in _entries(path):
            end = max(end, start + count)
    return -(-end // COUNT) * COUNT


def ensure(name: str, uid: int) -> bool:
    """Give the user a range where they have none.  Root only.

    Returns whether anything was added.
    """
    lacking = missing(name, uid)
    if not lacking:
        return False
    start = free_start()
    span = f"{start}-{start + COUNT - 1}"
    cmd = ["usermod"]
    if "subuid" in lacking:
        cmd += ["--add-subuids", span]
    if "subgid" in lacking:
        cmd += ["--add-subgids", span]
    subprocess.run([*cmd, name], check=True)
    log.info(
        "Gave %s subordinate ids %s for rootless podman (%s)",
        name,
        span,
        ", ".join(lacking),
    )
    # podman keeps the user namespace it set up without them until told.
    podman = shutil.which("podman")
    runuser = shutil.which("runuser")
    if podman and runuser:
        subprocess.run(
            [runuser, "-u", name, "--", podman, "system", "migrate"],
            capture_output=True,
            check=False,
            timeout=120,
        )
    return True


def doctor_report(name: str, uid: int) -> list[str]:
    """Issue lines for a user rootless podman cannot run builds as."""
    lacking = missing(name, uid)
    if not lacking:
        return []
    return [
        f"rootless podman: {name} has no {' or '.join(lacking)} range, so "
        "build containers will not unpack -- run `sudo ltvm install`"
    ]
