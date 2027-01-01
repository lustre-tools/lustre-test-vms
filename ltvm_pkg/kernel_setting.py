"""A kernel value ltvm sets now and at every boot.

host_cpufreq, host_ksm and host_map_count each say what value, whether
the host has it, and what keeps ltvm from changing it.  What ``ltvm
install`` and ``ltvm doctor`` do with that is the same for all three and
is here, and so is writing to /proc and /sys as a user who is not root.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, Protocol

from . import priv, site_config
from .findings import FAILURES, Finding, advice, fact

log = logging.getLogger("ltvm")


class Setting(Protocol):
    """What a module has to offer to be one; the modules are the objects."""

    NAME: str
    # What apply() does, after "`ltvm doctor --fix` ".
    OFFER: str

    @property
    def OPT_OUT(self) -> str | None:
        """The [host] key of /etc/ltvm.conf that keeps a host's own value."""

    def look(self) -> tuple[list[str], list[str]]:
        """What is wrong with the value here, and what else there is to
        say about it, a line each."""

    def wanted(self) -> bool:
        """Whether install has something to set here."""

    def left_alone(self) -> str | None:
        """Why ltvm may not change it here, or None."""

    def apply(self) -> str:
        """Set it now and at boot; what was done.  Raises FAILURES."""


def write(value: str, files: Sequence[Path]) -> None:
    """Write *value* to /proc or /sys files that do not depend on each
    other: where one cannot be written, the others may have been.

    Not priv.atomic_write: a kernel file cannot be replaced, only
    written to.
    """
    if not files:
        return
    if os.geteuid() == 0:
        for path in files:
            path.write_text(f"{value}\n")
        return
    r = subprocess.run(
        [*priv.sudo_prefix(), "tee", *map(str, files)],
        input=f"{value}\n",
        text=True,
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        why = (r.stderr or "").strip() or "sudo tee failed"
        raise RuntimeError(f"could not write {value} to {files[0]}: {why}")


def write_boot_file(path: Path, text: str) -> None:
    """Write the tmpfiles.d or sysctl.d file that sets it at boot."""
    try:
        priv.atomic_write(path, text)
    except (OSError, RuntimeError) as e:
        raise RuntimeError(f"could not write {path}: {e}") from e


def look(setting: Setting) -> dict[str, Any]:
    problems, notes = setting.look()
    return {
        "problems": problems,
        "left_alone": setting.left_alone(),
        "notes": notes,
        "can_fix": bool(problems) and setting.wanted(),
    }


def say(setting: Setting, data: dict[str, Any]) -> Iterator[Finding]:
    """What look() found, for doctor and install --verify.

    Advice: each makes VMs faster or smaller, or is margin for a large
    fork, and a host from before ltvm set it runs VMs without.
    """
    problems, why = data["problems"], data["left_alone"]
    if problems and why:
        yield fact(*(f"note: {p}; left as is ({why})" for p in problems))
    elif problems and not data["can_fix"]:
        yield advice(*problems)
    elif problems:
        yield advice(
            *problems,
            how=f"`ltvm doctor --fix` {setting.OFFER}",
            repair=setting.apply,
        )
    if data["notes"]:
        yield fact(*data["notes"])


def install(setting: Setting) -> None:
    """The install step.  A host without the value still runs VMs, so a
    failure is a warning."""
    # Asked first: what they say is about the host as it was.
    _, notes = setting.look()
    if setting.wanted():
        if why := setting.left_alone():
            log.info("%s: left as is (%s)", setting.NAME, why)
        else:
            opts_out = (
                f" ([host] {setting.OPT_OUT} = leave in {site_config.path()} "
                f"opts out)"
                if setting.OPT_OUT
                else ""
            )
            try:
                log.info("%s: %s%s", setting.NAME, setting.apply(), opts_out)
            except FAILURES as e:
                log.warning("%s: %s", setting.NAME, e)
    for line in notes:
        log.info("%s", line)
