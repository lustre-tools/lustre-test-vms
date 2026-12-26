"""Explicitly selected notes and small files. Never run them on import."""

from __future__ import annotations

import base64
import shlex
import sys
from pathlib import Path
from typing import Any

from .vm_net import run_ssh
from .vm_state import ClusterInfo, VMInfo

MAX_BYTES = 1024 * 1024
WARN_BYTES = 128 * 1024
Record = dict[str, Any]


def decode(repro: Record) -> dict[str, bytes]:
    """Validate all names and contents before creating any files."""
    result = {}
    if instructions := repro.get("instructions"):
        result["README"] = instructions.encode()
    seen = {"readme"}
    for entry in repro.get("files", []):
        name = entry["name"]
        if name.casefold() in seen:
            raise ValueError(f"duplicate or reserved reproducer name {name!r}")
        seen.add(name.casefold())
        result[name] = base64.b64decode(entry["base64"], validate=True)
    if not result:
        raise ValueError("empty reproducer")
    if sum(map(len, result.values())) > MAX_BYTES:
        raise ValueError("keep reproducer files and instructions within 1 MiB")
    return result


def _read(spec: str, guests: set[str]) -> tuple[str, bytes]:
    guest, sep, path = spec.partition(":")
    if not sep or "/" in guest:
        local = Path(spec).expanduser()
        if not local.is_file():
            raise ValueError(f"{spec}: expected a regular file")
        with local.open("rb") as f:
            return local.name, f.read(MAX_BYTES + 1)
    if guest not in guests or not path.startswith("/"):
        raise ValueError(f"{spec}: use a member VM and an absolute guest path")
    vm = VMInfo.load(guest)
    # A bounded read also handles a file that grows during the export.
    script = (
        "import base64,os,sys; p=sys.argv[1]; "
        "os.path.isfile(p) or sys.exit(1); "
        f"print(base64.b64encode(open(p,'rb').read({MAX_BYTES + 1})).decode())"
    )
    r = run_ssh(
        vm.ssh_host, shlex.join(["python3", "-c", script, path]), timeout=30
    )
    if r.returncode:
        raise ValueError(f"could not read guest file {spec}")
    return Path(path).name, base64.b64decode(r.stdout.strip(), validate=True)


def _ask(prompt: str) -> str:
    print(prompt, end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:
        raise ValueError("export cancelled")
    return line.rstrip("\n")


def collect(name: str, cluster: bool, args: Any) -> Record:
    guests = (
        {n.name for n in ClusterInfo.load(name).get_nodes()}
        if cluster
        else {name}
    )
    paths = list(args.include or [])
    notes = args.instructions or ""
    if args.instructions_file:
        if str(args.instructions_file) == "-":
            notes = sys.stdin.read(MAX_BYTES + 1)
        else:
            with args.instructions_file.open(encoding="utf8") as f:
                notes = f.read(MAX_BYTES + 1)
    if args.reproducer:
        print(
            "Include only files you can share. Keep the total under 1 MiB.",
            file=sys.stderr,
        )
        while spec := _ask("Host file or VM:/path (Enter to finish): "):
            paths.append(spec)
        if not notes:
            print(
                "Any instructions? End with a line containing just a dot.",
                file=sys.stderr,
            )
            lines = []
            while (line := _ask("> ")) != ".":
                lines.append(line)
            notes = "\n".join(lines)
    repro: Record = {}
    if notes:
        repro["instructions"] = notes
    size = len(notes.encode())
    for spec in paths:
        filename, data = _read(spec, guests)
        size += len(data)
        if size > MAX_BYTES:
            raise ValueError(
                "keep reproducer files and instructions within 1 MiB"
            )
        print(f"Including {filename} ({len(data)} bytes)", file=sys.stderr)
        repro.setdefault("files", []).append(
            {"name": filename, "base64": base64.b64encode(data).decode()}
        )
    if size > WARN_BYTES:
        print(
            "Large reproducer. Consider a smaller input or sharing it separately.",
            file=sys.stderr,
        )
    return repro


def extract(repro: Record, directory: Path) -> list[str]:
    files = decode(repro)
    directory.mkdir(mode=0o700)
    for name, data in files.items():
        with (directory / name).open("xb") as f:
            f.write(data)
    return list(files)
