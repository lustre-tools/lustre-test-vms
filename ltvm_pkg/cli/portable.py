"""ltvm export and import."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ..setup_schema import SETUP, Record, validate
from ..vm_state import VMInfo, VMNotFound
from .util import _emit_error, _error

LIMIT = 4 * 1024 * 1024
ERRORS = (
    RecursionError,
    OSError,
    ValueError,
    RuntimeError,
    VMNotFound,
    subprocess.SubprocessError,
    tarfile.TarError,
    zipfile.BadZipFile,
    EOFError,
)


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    exp = sub.add_parser(
        "export",
        parents=[common],
        help="Export a VM or cluster as portable JSON or an offline archive",
    )
    mode = exp.add_mutually_exclusive_group(required=True)
    mode.add_argument("name", nargs="?", help="VM or cluster to describe")
    mode.add_argument(
        "--schema", action="store_true", help="Print the setup JSON Schema"
    )
    formats = exp.add_mutually_exclusive_group()
    formats.add_argument(
        "--thick",
        action="store_true",
        help="Include offline payloads (requires -o FILE)",
    )
    formats.add_argument(
        "--thin",
        action="store_true",
        help="Reference images and kernels by digest (default)",
    )
    exp.add_argument(
        "--mount",
        action=argparse.BooleanOptionalAction,
        help="Override mount detection",
    )
    exp.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Write to a new file instead of stdout",
    )
    exp.add_argument(
        "--compact", action="store_true", help="Print a single line for pasting"
    )
    exp.add_argument(
        "--source-dir",
        type=Path,
        metavar="DIR",
        help="Write required local source attachments here",
    )
    exp.add_argument(
        "--reproducer",
        action="store_true",
        help="Ask for optional files and freeform instructions",
    )
    notes = exp.add_mutually_exclusive_group()
    notes.add_argument(
        "--instructions", help="Freeform text to read after import"
    )
    notes.add_argument(
        "--instructions-file",
        type=Path,
        metavar="FILE",
        help="Read instructions from a file or - for stdin",
    )
    exp.add_argument(
        "--include",
        action="append",
        metavar="[VM:]FILE",
        help="Include a small host file or VM:/path (repeatable)",
    )
    exp.set_defaults(func=cmd_export)
    imp = sub.add_parser(
        "import",
        parents=[common],
        help="Recreate a trusted setup from an archive, file, URL or pasted JSON",
    )
    imp.add_argument(
        "description",
        nargs="?",
        default="-",
        help="Archive, JSON file, HTTPS URL or - for JSON on stdin (default)",
    )
    imp.add_argument(
        "--name",
        help="New VM name or cluster prefix (default: first unused coN)",
    )
    imp.add_argument(
        "--source",
        action="append",
        metavar="[BUILD=]FILE",
        help="Supply a required source archive",
    )
    imp.add_argument(
        "--lustre-tree",
        action="append",
        metavar="[BUILD=]DIR",
        help="Replace a build with a local checkout",
    )
    imp.add_argument(
        "--dry-run",
        action="store_true",
        help="Check dependencies and show commands without creating anything",
    )
    imp.add_argument(
        "--extract-reproducer",
        type=Path,
        metavar="DIR",
        help="Only save the instructions and files to a new directory",
    )
    imp.set_defaults(func=cmd_import)


def cmd_export(args: argparse.Namespace) -> int:
    from ..setup_export import attach_sources, describe

    try:
        if args.thick and (
            not args.name or not args.output or args.source_dir or args.compact
        ):
            raise ValueError(
                "--thick requires NAME and -o FILE, without --source-dir or --compact"
            )
        paths: dict[str, Path] = {}
        vms: dict[str, VMInfo] = {}
        if args.schema:
            doc = SETUP
        else:
            doc = describe(args.name, args.mount, sources=paths, vms=vms)
        if (
            args.reproducer
            or args.include
            or args.instructions
            or args.instructions_file
        ):
            from ..setup_reproducer import collect

            if not args.name:
                raise ValueError("a reproducer needs a VM or cluster")
            if repro := collect(args.name, doc["kind"] == "cluster", args):
                doc["reproducer"] = repro
                validate(doc)
        if args.source_dir:
            if not args.name:
                raise ValueError("--source-dir needs a VM or cluster")
            attach_sources(doc, paths, args.source_dir)
        data = (
            json.dumps(doc, separators=(",", ":"))
            if args.compact
            else json.dumps(doc, indent=2)
        ) + "\n"
        if len(data) > LIMIT:
            raise ValueError("description too large")
        if args.thick:
            from ..setup_archive import write_archive

            write_archive(args.output, doc, vms)
        elif args.output:
            with args.output.open("x") as f:
                f.write(data)
        else:
            sys.stdout.write(data)
        return 0
    except ERRORS as e:
        return _error(str(e), args.json)


def _unique(pairs: list[tuple[str, Any]]) -> Record:
    obj: Record = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _paste() -> str:
    print("Paste an ltvm JSON description:", file=sys.stderr)
    lines = []
    depth = 0
    quoted = escaped = False
    size = 0
    for line in sys.stdin:
        lines.append(line)
        size += len(line)
        if size > LIMIT:
            raise ValueError("description too large")
        for char in line:
            if escaped:
                escaped = False
            elif char == "\\" and quoted:
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted:
                depth += int(char in "{[") - int(char in "}]")
        if depth <= 0 and line.strip():
            break
    return "".join(lines)


def read_description(location: str) -> tuple[Record, Path | None]:
    directory = None
    if location == "-":
        data = _paste() if sys.stdin.isatty() else sys.stdin.read(LIMIT + 1)
    else:
        path = Path(location)
        directory = path.absolute().parent
        with path.open(encoding="utf8") as f:
            data = f.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("description too large")
    doc = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(doc, dict):
        raise ValueError("expected a JSON object")
    return doc, directory


def _open_input(
    location: str, stack: ExitStack
) -> tuple[Record, Path | None, zipfile.ZipFile | None, Record]:
    from ..setup_archive import inspect

    if location.startswith("https://"):
        with urllib.request.urlopen(location, timeout=30) as stream:
            if not stream.geturl().startswith("https://"):
                raise ValueError("expected HTTPS")
            start = stream.read(4)
            if start != b"PK\x03\x04":
                data = start + stream.read(LIMIT)
                if len(data) > LIMIT:
                    raise ValueError("description too large")
                return (
                    json.loads(data, object_pairs_hook=_unique),
                    None,
                    None,
                    {},
                )
            tmp = stack.enter_context(tempfile.TemporaryFile())
            tmp.write(start)
            shutil.copyfileobj(stream, tmp, 1024 * 1024)
            tmp.seek(0)
        z = stack.enter_context(zipfile.ZipFile(tmp))
    elif location != "-" and zipfile.is_zipfile(location):
        z = stack.enter_context(zipfile.ZipFile(location))
    else:
        doc, directory = read_description(location)
        return doc, directory, None, {}
    doc, index = inspect(z)
    return doc, None, z, index


def cmd_import(args: argparse.Namespace) -> int:
    with ExitStack() as stack:
        return _import(args, stack)


def _import(args: argparse.Namespace, stack: ExitStack) -> int:
    from ..setup_import import available, execute, plan

    try:
        doc, directory, archive, index = _open_input(args.description, stack)
        nodes = validate(doc)
        repro = doc.get("reproducer")
        if args.extract_reproducer:
            from ..setup_reproducer import extract

            if args.name or args.dry_run or args.source or args.lustre_tree:
                raise ValueError(
                    "--extract-reproducer is a standalone operation"
                )
            if not repro:
                raise ValueError("this setup has no reproducer")
            saved = extract(repro, args.extract_reproducer)
            if args.json:
                print(json.dumps({"files": saved}))
            else:
                print(f"Saved in {args.extract_reproducer}: {', '.join(saved)}")
            return 0
        name = args.name or available(nodes, doc["kind"] == "vm")
        interactive = sys.stdin.isatty() and not args.json and not args.dry_run
        if interactive and not args.name:
            print(
                f"New {doc['kind']} name [{name}]: ",
                end="",
                file=sys.stderr,
                flush=True,
            )
            reply = sys.stdin.readline()
            if not reply:
                raise ValueError("import cancelled")
            name = reply.strip() or name
        p = plan(
            doc,
            name,
            directory=directory,
            source=args.source,
            lustre_tree=args.lustre_tree,
            offline=archive is not None,
        )
        summary = dict(
            name=name,
            kind=doc["kind"],
            nodes=len(nodes),
            memory_mib=len(nodes) * doc["defaults"]["memory_mib"],
            fetch=p.fetch,
            sources=p.sources,
            commands=[p.create, *p.after],
            problems=p.problems,
        )
        if repro:
            files = [f["name"] for f in repro.get("files", [])]
            notes = repro.get("instructions", "")
            summary["reproducer"] = {"instructions": notes, "files": files}
            if not args.json:
                print("Reproducer (for manual use)", file=sys.stderr)
                if notes:
                    print(notes, file=sys.stderr)
                if files:
                    print(
                        f"Files: {', '.join(files)}. Save with --extract-reproducer DIR.",
                        file=sys.stderr,
                    )
        if not args.json:
            import shlex

            print(
                f"{name}: {len(nodes)} VM(s), {summary['memory_mib']} MiB, "
                f"{doc['filesystem']['backend']}, fresh disks",
                file=sys.stderr,
            )
            for key, src in p.sources.items():
                print(f"  {key}: {src}", file=sys.stderr)
            if args.dry_run:
                for cmd in [*p.fetch, p.create, *p.after]:
                    print("ltvm " + shlex.join(cmd))
            if p.problems:
                raise ValueError("\n".join(p.problems))
        if archive and not p.problems:
            from ..setup_archive import restore

            summary["archive"] = index
            root = restore(archive, doc, index, name, p.create, args.dry_run)
            if root:
                summary["import_dir"] = str(root)
            elif not args.json:
                print(
                    "Verified offline archive. No downloads or builds needed.",
                    file=sys.stderr,
                )
        elif not args.dry_run and not p.problems:
            execute(doc, p)
        if args.json:
            print(json.dumps({**summary, "dry_run": args.dry_run}, indent=2))
        return int(bool(p.problems))
    except subprocess.CalledProcessError as e:
        return _emit_error(str(e), args.json, code=max(1, e.returncode))
    except ERRORS as e:
        return _error(str(e), args.json)
