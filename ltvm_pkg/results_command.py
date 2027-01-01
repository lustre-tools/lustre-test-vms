"""`ltvm suite results` and `ltvm suite logs`: read a queue's or a run's
results directory, which may be a copy from another machine.

Both answer in JSON, from the document of suite_results; `suite logs
--print` writes the logs themselves.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import suite_results
from .cli.util import EXIT_NOT_FOUND, _emit_error
from .queue_base import subname
from .suite_results import NoResults

# How many lines --grep returns; `--print --grep` has no limit.
MAX_MATCHES = 1000


def _reader_left() -> int:
    """The pipe's reader, `head` say, has what it wanted."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


def _brief(doc: dict[str, Any]) -> dict[str, Any]:
    """What a consumer asks first: how it went, and each failure with
    its logs."""
    failures = [
        {"test_set": s["id"], **t}
        for s in doc["test_sets"]
        for t in s["subtests"]
        if t["status"] in suite_results.FAILED
    ]
    return {
        "schema": doc["schema"],
        "session": doc["session"],
        "test_sets": [
            {k: v for k, v in s.items() if k not in ("subtests", "runs")}
            for s in doc["test_sets"]
        ],
        "failures": [t for t in failures if t["final"]],
        # Failures of subtests that ran again, after an eviction.
        "superseded": [t for t in failures if not t["final"]],
        "crashes": [
            {"run": r["id"], **c} for r in doc["runs"] for c in r["crashes"]
        ],
    }


def _say(said: dict[str, Any]) -> int:
    try:
        print(json.dumps(said, indent=2), flush=True)
    except BrokenPipeError:
        return _reader_left()
    return 0


def cmd_suite_results(args: argparse.Namespace) -> int:
    try:
        doc = suite_results.load(Path(args.dir))
    except NoResults as e:
        return _emit_error(str(e), True, code=EXIT_NOT_FOUND)
    return _say(doc if args.all else _brief(doc))


def _sets(doc: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """The test sets of a suite, by id or by name."""
    sets: list[dict[str, Any]] = doc["test_sets"]
    found = [s for s in sets if s["id"] == name]
    found = found or [s for s in sets if s["name"] == name]
    if not found:
        have = ", ".join(s["id"] for s in sets)
        raise NoResults(f"no suite {name!r} here; there is {have}")
    return found


def _subtests(sets: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    want = subname(name)
    found = [
        t for s in sets for t in s["subtests"] if subname(t["name"]) == want
    ]
    if not found:
        raise NoResults(
            f"no subtest {want!r} in {', '.join(s['id'] for s in sets)}"
        )
    return found


def _by_id(doc: dict[str, Any], log_id: str) -> dict[str, Any]:
    subtests = (t for s in doc["test_sets"] for t in s["subtests"])
    for logs in (doc["logs"], *(t["logs"] for t in subtests)):
        for log in logs:
            if log["id"] == log_id:
                return dict(log)
    raise NoResults(f"no log {log_id!r} here")


def select(doc: dict[str, Any], args: argparse.Namespace) -> list[dict]:
    """The logs that the arguments name."""
    if args.id:
        logs = [_by_id(doc, args.id)]
    elif args.subtest:
        logs = []
        for t in _subtests(_sets(doc, args.suite), args.subtest):
            row = {k: t[k] for k in ("status", "final")}
            if "iteration" in t:
                row["iteration"] = t["iteration"]
            logs += [{**x, "subtest": t["name"], **row} for x in t["logs"]]
    else:
        logs = list(doc["logs"])
        if args.suite:
            ids = {s["id"] for s in _sets(doc, args.suite)}
            logs = [x for x in logs if x.get("test_set") in ids]
    return [
        x
        for x in logs
        if (not args.node or x["node"] == args.node)
        and (not args.kind or x["kind"] in args.kind)
        and (not args.run or x.get("run") == args.run)
    ]


def _print(root: Path, logs: list[dict], pattern: re.Pattern | None) -> None:
    """The logs' own bytes, each under a line with its id when there is
    more than one."""
    out = sys.stdout.buffer
    for log in logs:
        if len(logs) > 1:
            out.write(f"==> {log['id']} <==\n".encode())
        if pattern is None:
            for chunk in suite_results.read_log(root, log):
                out.write(chunk)
        else:
            for _, line in _lines(root, log):
                if pattern.search(line):
                    out.write(f"{line}\n".encode())
    out.flush()


def _lines(root: Path, log: dict[str, Any]) -> list[tuple[int, str]]:
    data = b"".join(suite_results.read_log(root, log))
    text = data.decode(errors="replace").replace("\r\n", "\n")
    return list(enumerate(text.split("\n"), 1))


def _grep(root: Path, logs: list[dict], pattern: re.Pattern) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    total = 0
    for log in logs:
        for n, line in _lines(root, log):
            if pattern.search(line):
                total += 1
                if len(matches) < MAX_MATCHES:
                    matches.append(
                        {
                            "id": log["id"],
                            "node": log["node"],
                            "line": n,
                            "text": line,
                        }
                    )
    return {
        "searched": [x["id"] for x in logs],
        "matched": total,
        "matches": matches,
    }


def cmd_suite_logs(args: argparse.Namespace) -> int:
    root = Path(args.dir)
    pattern = None
    try:
        if args.grep:
            # grep's own way to write "or", which matches nothing here.
            pattern = re.compile(args.grep.replace(r"\|", "|"), re.I)
        doc = suite_results.load(root)
        logs = select(doc, args)
        if args.print or pattern:
            logs = [
                x
                for x in logs
                if x.get("ranges") != []
                # Gigabytes of memory, unless they were asked for.
                and (x["kind"] != "vmcore" or args.id or args.kind)
            ]
            if not logs:
                raise NoResults("no log matches; list them without --print")
        if args.print:
            _print(root, logs, pattern)
            return 0
        said = _grep(root, logs, pattern) if pattern else {"logs": logs}
    except re.error as e:
        return _emit_error(f"--grep {args.grep!r}: {e}", True)
    except BrokenPipeError:
        return _reader_left()
    except (NoResults, OSError) as e:
        return _emit_error(str(e), True, code=EXIT_NOT_FOUND)
    return _say(said)
