"""Each run's serial console, whole, in its results directory.

A VM's console is one file on the host that grows for as long as its
QEMU lives, through guest reboots, crashes and power cycles.  A run's
part of it is what was written between the run's launch and its end:
mark() notes where the file ends as a run starts, and save() copies the
rest to `console.<node>.log`, crash output included, when it is over.

The file starts again when the VM's QEMU does, so the mark also has a
hash of the bytes before it, and a log that no longer holds them there
is taken from its start.  A caller without a mark (`suite collect`, a
VM on another host) finds the run by the line suite_run.start() has
every node print, note_command().

What was saved, and what could not be, goes to `console.json` beside
the logs.  Nothing here raises for a console it cannot get: a run's
results never depend on it.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
from pathlib import Path
from typing import IO, Any

from . import remote_host
from .vm_state import VMInfo, VMNotFound

RECORD = "console.json"
# A whole sanity leaves a few MiB a node.  A log past the cap keeps its
# head and its tail, with a line in between that says what is gone.
CAP = 64 << 20
# How much of the log before the mark is hashed.
CHECK = 256
NOTE = "ltvm: suite run "
_NOTED = re.compile(NOTE.encode() + rb"(\S+)")

_ERRORS = (OSError, ValueError, VMNotFound, subprocess.SubprocessError)


def note_command(run_id: str) -> str:
    """The guest command that marks the run's start on the console.  At
    "critical", which a guest booted with a low loglevel= prints too."""
    return f"echo '<2>{NOTE}{run_id}' > /dev/kmsg || :"


def file_name(node: str) -> str:
    return f"console.{node}.log"


def _check(f: IO[bytes], offset: int) -> str:
    start = max(0, offset - CHECK)
    f.seek(start)
    return hashlib.sha1(f.read(offset - start)).hexdigest()


def mark(nodes: list[str]) -> dict[str, dict[str, Any]]:
    """Where each node's console log ends now.  A node whose log this
    host does not have is left out."""
    out: dict[str, dict[str, Any]] = {}
    for node in nodes:
        try:
            vm = VMInfo.load(node)
            if remote_host.host_of(vm):
                continue
            with open(vm.log_path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                out[node] = {"offset": size, "before": _check(f, size)}
        except _ERRORS:
            continue
    return out


def _runs(f: IO[bytes]) -> list[tuple[int, str]]:
    """Where each run in the log starts."""
    out = []
    at = 0
    f.seek(0)
    for line in f:
        if m := _NOTED.search(line):
            out.append((at, m[1].decode(errors="replace")))
        at += len(line)
    return out


def _span(
    f: IO[bytes], run_id: str, marked: dict[str, Any] | None
) -> tuple[int, int, dict[str, Any]]:
    """The run's bytes in a log, and how its start was found."""
    size = f.seek(0, os.SEEK_END)
    if marked:
        offset = int(marked["offset"])
        if offset <= size and _check(f, offset) == marked["before"]:
            return offset, size, {"from": "launch"}
        return 0, size, {"from": "log start", "restarted": True}
    if not run_id:
        return 0, size, {"from": "log start"}
    runs = _runs(f)
    for i in reversed(range(len(runs))):
        if runs[i][1] == run_id:
            # Up to the next run, for one that is collected late.
            end = runs[i + 1][0] if i + 1 < len(runs) else size
            return runs[i][0], end, {"from": "marker"}
    raise ValueError(
        f"no '{NOTE}{run_id}' line in the console log: the log started "
        "again since, or the run was started without one"
    )


def _copy(src: IO[bytes], start: int, end: int, out: IO[bytes]) -> None:
    src.seek(start)
    left = end - start
    while left > 0 and (chunk := src.read(min(left, 1 << 20))):
        out.write(chunk)
        left -= len(chunk)


def _write(
    src: IO[bytes], start: int, end: int, path: Path, cap: int
) -> dict[str, Any]:
    """Copy src[start:end] to *path*, without its middle past *cap*."""
    tmp = path.with_name(f".{path.name}.tmp")
    gone: dict[str, Any] = {}
    try:
        with open(tmp, "wb") as out:
            if end - start <= cap:
                _copy(src, start, end, out)
            else:
                head = cap // 4
                left_out = end - start - cap
                _copy(src, start, start + head, out)
                gone = {"left_out": left_out, "gap_at": out.tell()}
                out.write(
                    f"\n[ltvm: {left_out} bytes of this console are left "
                    "out here]\n".encode()
                )
                _copy(src, end - (cap - head), end, out)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return gone


def _remote_log(vm: VMInfo) -> bytes:
    """The whole console log of a VM on another host."""
    r = remote_host.run_host_ltvm(
        remote_host.host_of(vm),
        ["vm", "console-log", vm.name, "--lines", str(1 << 31)],
        timeout=300,
    )
    if r.returncode != 0:
        why = (r.stderr or r.stdout).strip()[-300:]
        raise OSError(f"{remote_host.host_of(vm)}: {why}")
    return r.stdout.encode()


def _save_node(
    node: str, path: Path, run_id: str, marked: dict | None, cap: int
) -> dict[str, Any]:
    vm = VMInfo.load(node)
    entry: dict[str, Any] = {"hostname": vm.fork_hostname or node}
    if remote_host.host_of(vm):
        log: IO[bytes] = io.BytesIO(_remote_log(vm))
    else:
        log = open(vm.log_path, "rb")
    with log:
        start, end, how = _span(log, run_id, marked)
        gone = _write(log, start, end, path, cap)
    return {
        "file": path.name,
        **entry,
        **how,
        "bytes": path.stat().st_size,
        **gone,
    }


def load(dest: Path) -> dict[str, dict[str, Any]]:
    """What save() recorded for each node of the run in *dest*."""
    try:
        data = json.loads((dest / RECORD).read_text())
    except (OSError, ValueError):
        return {}
    nodes = data.get("nodes") if isinstance(data, dict) else None
    return nodes if isinstance(nodes, dict) else {}


def save(
    nodes: list[str],
    dest: Path,
    run_id: str = "",
    marks: dict[str, dict[str, Any]] | None = None,
    cap: int = CAP,
) -> dict[str, dict[str, Any]]:
    """Copy each node's console since the run's launch into *dest*, and
    record it.  Without a run id, the whole log."""
    had = load(dest)
    record: dict[str, dict[str, Any]] = {}
    for node in nodes:
        path = dest / file_name(node)
        try:
            dest.mkdir(parents=True, exist_ok=True)
            record[node] = _save_node(
                node, path, run_id, (marks or {}).get(node), cap
            )
        except _ERRORS as e:
            # A VM started again since the last collect has lost the
            # run's console, and the copy made then is the only one.
            record[node] = (
                had[node]
                if had.get(node, {}).get("file") and path.is_file()
                else {"error": str(e)}
            )
    try:
        (dest / RECORD).write_text(json.dumps({"nodes": record}, indent=1))
    except OSError:
        pass
    return record
