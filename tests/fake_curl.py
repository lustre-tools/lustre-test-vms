"""A curl for ltvm_pkg/download.py that needs no network."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ltvm_pkg import download


@contextmanager
def fake_curl(
    content: bytes | Mapping[str, bytes],
) -> Iterator[list[list[str]]]:
    """Every URL has *content*, or those in it have theirs and the others
    a 404.  Yields the commands that ran."""
    cmds: list[list[str]] = []

    def popen(cmd: list[str], **kw: object) -> SimpleNamespace:
        assert cmd[0] == "curl"
        cmds.append(cmd)
        found = content if isinstance(content, bytes) else content.get(cmd[-1])
        if found is not None:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(found)
        rc = 22 if found is None else 0
        return SimpleNamespace(wait=lambda timeout=None: rc)

    with patch.object(download.subprocess, "Popen", popen):
        yield cmds
