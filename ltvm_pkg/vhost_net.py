"""vhost-net on the host: is it there, and loading it.

ltvm turns on vhost=on for its virtio-net NICs when QEMU can open
/dev/vhost-net (qemu_run.vhost_net_usable).  This module is the host
side: whether the vhost_net module is loaded and loads at boot, whether
the ltvm user can open the device, and whether a modprobe rule blocks
it, for `ltvm doctor` and `ltvm install`.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .findings import Finding, advice, fact

log = logging.getLogger(__name__)

DEVICE = Path("/dev/vhost-net")
MODULES_LOAD = Path("/etc/modules-load.d/ltvm-vhost-net.conf")
UDEV_RULE = Path("/etc/udev/rules.d/70-ltvm-vhost-net.rules")
ACCESS_MODE = 0o660
UDEV_TEXT = (
    "# ltvm: unprivileged QEMUs open /dev/vhost-net for vhost=on NICs\n"
    'KERNEL=="vhost-net", GROUP="{group}", MODE="{mode:04o}"\n'
)
# vhost_net and what it needs; a host-wide module blocker may list any.
MODULES = ("vhost_net", "vhost", "vhost_iotlb", "tap", "tun")


class Blocked(RuntimeError):
    """A modprobe rule on this host refuses to load vhost_net."""


def blocked(showconfig: str | None = None) -> list[str]:
    """The vhost_net modules a modprobe ``install`` rule refuses to load.

    A rule like ``install vhost_net /bin/false`` is an admin's decision
    to keep the module out; ltvm reports it and leaves it alone.
    """
    if showconfig is None:
        modprobe = shutil.which("modprobe") or "/sbin/modprobe"
        try:
            r = subprocess.run(
                [modprobe, "--showconfig"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        showconfig = r.stdout
    found = []
    for line in showconfig.splitlines():
        m = re.match(r"install\s+(\S+)\s+(.*)$", line.strip())
        if not m or m.group(1).replace("-", "_") not in MODULES:
            continue
        cmd = m.group(2)
        if re.search(r"(^|[\s;&|])(/bin/|/usr/bin/)?(false|true)\b", cmd) and (
            "modprobe" not in cmd
        ):
            found.append(m.group(1))
    return found


def loaded() -> bool:
    return Path("/sys/module/vhost_net").is_dir()


def persistent() -> bool:
    """Whether some modules-load.d file loads vhost_net at boot."""
    for d in ("/etc/modules-load.d", "/usr/lib/modules-load.d"):
        for f in Path(d).glob("*.conf"):
            try:
                words = f.read_text().split()
            except OSError:
                continue
            if "vhost_net" in words or "vhost-net" in words:
                return True
    return False


def _group_gid() -> int | None:
    """The gid of the group install gives unprivileged VMs, if it exists."""
    import grp

    from .rootless import GROUP

    try:
        return grp.getgrnam(GROUP).gr_gid
    except KeyError:
        return None


def access_problem() -> str | None:
    """How /dev/vhost-net falls short of what install sets, or None.

    Install gives the ltvm group read-write access, as it gives that
    group the VM directories, so an unprivileged QEMU can open it.  A
    host without the group runs QEMU as root and needs nothing.
    """
    import grp

    from .rootless import GROUP

    gid = _group_gid()
    if gid is None:
        return None
    problems = []
    if not UDEV_RULE.is_file():
        problems.append(f"no {UDEV_RULE}")
    if DEVICE.exists():
        st = DEVICE.stat()
        mode = st.st_mode & 0o777
        if st.st_gid != gid or mode & 0o060 != 0o060:
            try:
                group = grp.getgrgid(st.st_gid).gr_name
            except KeyError:
                group = str(st.st_gid)
            problems.append(
                f"{DEVICE} is group {group} mode {mode:04o} "
                f"(want {GROUP} {ACCESS_MODE:04o})"
            )
    return "; ".join(problems) or None


def ensure_access() -> None:
    """Give the ltvm group read-write /dev/vhost-net, now and at boot."""
    from .priv import atomic_write, sudo_run
    from .rootless import GROUP

    if _group_gid() is None:
        return
    atomic_write(UDEV_RULE, UDEV_TEXT.format(group=GROUP, mode=ACCESS_MODE))
    if shutil.which("udevadm"):
        sudo_run(["udevadm", "control", "--reload"], check=False, quiet=True)
    if DEVICE.exists():
        sudo_run(["chgrp", GROUP, str(DEVICE)], quiet=True)
        sudo_run(["chmod", f"{ACCESS_MODE:04o}", str(DEVICE)], quiet=True)


def ensure() -> None:
    """Load vhost_net now and at every boot, and give the ltvm group the
    device, unless the host forbids the module."""
    from .priv import atomic_write, sudo_run

    rules = blocked()
    if rules:
        raise Blocked(
            f"a modprobe install rule blocks {', '.join(rules)}; "
            f"left as the host's admin set it"
        )
    if not loaded():
        sudo_run(["modprobe", "vhost_net"], quiet=True)
    if not persistent():
        atomic_write(
            MODULES_LOAD, "# ltvm: virtio-net NICs with vhost=on\nvhost_net\n"
        )
    ensure_access()


def look(qemu_as_user: bool) -> dict[str, Any]:
    """vhost-net here, as data.

    *qemu_as_user*: VMs here run QEMU as the user (a set-up host), so
    the user must be able to open the device; otherwise QEMU is root.
    """
    from .qemu_run import vhost_net_setting

    seen: dict[str, Any] = {
        "note": None,
        "problems": [],
        "access": None,
        "closed_to_user": False,
    }
    if vhost_net_setting() == "off":
        seen["note"] = "off ([network] vhost_net or LTVM_VHOST_NET)"
    elif rules := blocked():
        seen["note"] = (
            f"blocked by a modprobe install rule for {', '.join(rules)}; "
            f"NICs run without it (not overridden)"
        )
    else:
        if not loaded():
            seen["problems"].append("the vhost_net module is not loaded")
        if not persistent():
            seen["problems"].append("nothing loads vhost_net at boot")
        seen["access"] = access_problem()
        # The device is the group's, but this login is not in it yet.
        seen["closed_to_user"] = (
            qemu_as_user
            and not seen["access"]
            and DEVICE.exists()
            and not os.access(DEVICE, os.R_OK | os.W_OK)
        )
    return seen


def say(seen: dict[str, Any]) -> Iterator[Finding]:
    """look() in words.  Advice: NICs run without vhost, only slower."""
    if seen["note"]:
        yield fact(f"vhost-net: {seen['note']}")
        return
    if seen["problems"]:
        # ensure() puts the access right too.
        yield advice(f"vhost-net: {'; '.join(seen['problems'])}", repair=_load)
    elif seen["access"]:
        yield advice(f"vhost-net: {seen['access']}", repair=_open)
    if seen["closed_to_user"]:
        yield advice(
            f"vhost-net: this user cannot open {DEVICE}, so NICs run "
            f"without it; log in again if you were just added to the "
            f"ltvm group"
        )
    elif not seen["problems"] and not seen["access"]:
        yield fact("vhost-net: ok")


def _load() -> str:
    ensure()
    return f"modprobe vhost_net, {MODULES_LOAD}"


def _open() -> str:
    ensure_access()
    return f"{UDEV_RULE}, applied to {DEVICE}"
