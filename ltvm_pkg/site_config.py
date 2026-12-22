"""/etc/ltvm.conf: settings an admin makes once for every user on a host."""

from __future__ import annotations

import configparser
import os
from pathlib import Path


def path() -> Path:
    return Path(os.environ.get("LTVM_SITE_CONFIG") or "/etc/ltvm.conf")


def load(
    *, interpolation: bool = True, strict: bool = False
) -> configparser.ConfigParser:
    """The site file, parsed; empty if it is missing or cannot be opened,
    or with *strict* the OSError.

    Raises configparser.Error for a file that does not parse, one that is
    not text in the locale's encoding included.
    """
    if interpolation:
        parser = configparser.ConfigParser()
    else:
        parser = configparser.ConfigParser(interpolation=None)
    try:
        if strict:
            parser.read_string(path().read_text())
        else:
            parser.read(path())
    except UnicodeDecodeError as e:
        raise configparser.Error(str(e)) from e
    return parser


def leave_reason(key: str) -> str | None:
    """Why ltvm must not change the host's *key*, or None if it may: the
    file says ``[host] key = leave``, or does not parse and may say so."""
    try:
        if load().get("host", key, fallback="").strip() != "leave":
            return None
    except configparser.Error as e:
        return f"{path()} does not parse: {' '.join(str(e).split())}"
    return f"[host] {key} = leave"
