"""One document of what a suite queue or a suite run came to: the
session, its test sets, their subtests, and every log of each.

It is derived from what is on disk, so it can be asked for at any time:
while the queue runs, after its runner died, and from a copy of the
directory on another machine.  A queue or a run writes it as
results.json when it ends.  docs/CI_RESULTS.md has the schema.

Who passed is not decided here: a subtest's last word is
queue_summary.job_history's, and a queue's result is summarize()'s.
What this adds is what became of the subtest a run stopped in, whose row
in results.yml has no status, and where each subtest is in the logs
(log_cuts).
"""

from __future__ import annotations

import gzip
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import (
    crash_text,
    failure_capture,
    host_dump,
    log_cuts,
    queue_base,
    queue_summary,
    run_console,
    run_record,
    suite_require,
    suite_run,
)
from .queue_base import STATE, subname, suite_label
from .queue_job import Job

SCHEMA = "ltvm-results/1"
FILE = "results.json"
# What a run told ltvm last, for a results directory that no queue made.
STATUS = "status.json"

# What a subtest without a status of its own was in when its run ended.
_ENDED = {
    "crash": "CRASH",
    "timeout": "TIMEOUT",
    "lost": "ABORT",
    "died": "ABORT",
    "evicted": "ABORT",
    "vanished": "ABORT",
}
# What ltvm adds to a run's command line for itself.
_OURS = re.compile(r"LTVM_|DEBUG_SIZE$")
FAILED = ("FAIL", "CRASH", "TIMEOUT", "ABORT", "UNFINISHED", "NOT_RUN")

# sanity.test_27a.debug_log.co1-oss.1798690801.log
_SUBTEST_LOG = re.compile(
    r"^(?P<suite>[^.]+)\.(?P<test>test_[^.]+)\.(?P<kind>\w+)"
    r"(?:\.(?P<host>[^.]+?))?(?:\.\d+)?(?:\.log)?(?:\.gz)?$"
)
_SUITE_LOG = re.compile(r"^[^.]+\.suite_log\.(?P<host>[^.]+)\.log$")
_NODE_YML = re.compile(r"^node\.(?P<host>[^.]+)\.yml$")
_CAPTURED = re.compile(r"^(?P<kind>\w+)\.(?P<node>.+?)\.(?:log|txt)(?:\.gz)?$")
_KINDS = {
    "out": "output",
    "results.yml": "results",
    "inputs.json": "inputs",
    "crash-dmesg.txt": "crash_dmesg",
    host_dump.DMESG: "crash_dmesg",
    host_dump.VMCORE: "vmcore",
}
_YML_FIELDS = {
    "architecture": "arch",
    "os_distribution": "distro",
    "kernel_version": "kernel",
    "version": "lustre_version",
    "file_system": "fstype",
}


class NoResults(Exception):
    pass


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# -- what the runs left on disk


def _node_yml(path: Path) -> dict[str, Any]:
    """What test-framework wrote of a node: system, NIDs, targets."""
    out: dict[str, Any] = {"nids": [], "targets": []}
    in_nids = False
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return {}
    for line in text.splitlines():
        key, _, value = line.strip().partition(": ")
        if in_nids and line.lstrip().startswith("- "):
            nid = line.strip()[2:]
            if nid not in out["nids"]:
                out["nids"].append(nid)
            continue
        in_nids = line.strip() == "nids:"
        if key in _YML_FIELDS and value not in ("", "NA"):
            out[_YML_FIELDS[key]] = value
        elif key == "mem_size" and value.split()[0].isdigit():
            out["mem_total_mb"] = int(value.split()[0]) >> 10
        elif key == "node_type" and value not in out["targets"]:
            out["targets"].append(value)
    return out


class _Run:
    """One attempt's directory: its files, consoles and nodes."""

    def __init__(self, root: Path, job: Job, att: dict, tag: str) -> None:
        self.root, self.job, self.att, self.tag = root, job, att, tag
        self.id = str(att["run_id"])
        where = att.get("dest") or att.get("diagnostics")
        self.dir = root / where if where else None
        self.inputs = (self.dir and run_record.load(self.dir)) or {}
        self.consoles = run_console.load(self.dir) if self.dir else {}
        topo = self.inputs.get("topology") or {}
        self.node_names = list(topo.get("nodes") or self.consoles) or [
            str(att["vm"])
        ]
        self.exec_node = topo.get("exec_node") or self.node_names[0]
        # The guests log their hostnames, which in a fork are another's.
        self.hosts = {n: n for n in self.node_names} | {
            str(c["hostname"]): n
            for n, c in self.consoles.items()
            if c.get("hostname")
        }
        self.missing: list[dict[str, Any]] = []
        self.logs: list[dict[str, Any]] = []
        self.by_test: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.cuts: dict[str, log_cuts.Cuts] = {}
        self.console_logs: dict[str, dict[str, Any]] = {}
        self.suite_logs: list[dict[str, Any]] = []
        self.panics: dict[str, tuple[int, dict[str, Any]]] = {}
        self._files()
        self._consoles()

    # -- files

    def _files(self) -> None:
        if self.dir is None:
            return
        for directory, dirs, names in os.walk(self.dir):
            suite_run.prune_stages(directory, dirs)
            dirs.sort()
            for name in sorted(names):
                self._file(Path(directory) / name)

    def _file(self, path: Path) -> None:
        assert self.dir is not None
        rel = path.relative_to(self.dir)
        if rel.as_posix() == FILE:
            return
        kind, node = "other", None
        subtest: tuple[str, str] | None = None
        name = path.name
        if rel.parts[0] == "failure" and (m := _CAPTURED.match(name)):
            kind, node = m["kind"], m["node"]
        elif name in _KINDS:
            kind = _KINDS[name]
        elif m := _SUITE_LOG.match(name):
            kind, node = "suite_log", self.hosts.get(m["host"], m["host"])
        elif m := _NODE_YML.match(name):
            kind, node = "node", self.hosts.get(m["host"], m["host"])
        elif name.endswith(".yml"):
            kind = "results"
        elif m := _SUBTEST_LOG.match(name):
            kind = m["kind"]
            if m["host"]:
                node = self.hosts.get(m["host"], m["host"])
            subtest = m["suite"], m["test"]
        elif len(rel.parts) == 1 and name in {
            run_console.file_name(n) for n in self.consoles
        }:
            kind, node = "console", name[len("console.") : -len(".log")]
        if node is None and kind not in ("other", "results"):
            # A cluster's crash files are in a directory per node.
            node = (
                rel.parts[0]
                if rel.parts[0] in self.node_names
                else self.exec_node
            )
        try:
            size = path.stat().st_size
        except OSError:
            return
        log = {
            **_log(self.root, path, kind, size, node),
            "run": self.id,
            "test_set": self.tag,
        }
        if subtest:
            log["subtest"] = subtest[1]
            self.by_test.setdefault(subtest, []).append(log)
        if kind == "suite_log":
            self.suite_logs.append(log)
        if kind == "console" and node:
            self.console_logs[node] = log
        self.logs.append(log)

    def scan(self, log: dict[str, Any]) -> log_cuts.Cuts:
        path = log["path"]
        if path not in self.cuts:
            read = (
                log_cuts.of_console
                if log["kind"] == "console"
                else log_cuts.of_suite_log
            )
            try:
                self.cuts[path] = read(self.root / path)
            except OSError:
                self.cuts[path] = log_cuts.Cuts()
        return self.cuts[path]

    # -- consoles

    def _consoles(self) -> None:
        for node, rec in self.consoles.items():
            log = self.console_logs.get(node)
            if log is None:
                self._miss("console", node, rec.get("error") or "not saved")
                continue
            for key in ("restarted", "left_out"):
                if rec.get(key):
                    log[key] = rec[key]
            data = _bytes(self.root / log["path"])
            self.cuts[log["path"]] = log_cuts.scan(data, console=True)
            if found := crash_text.panics(data):
                why = crash_text.describe(data, found[-1])
                self.panics[node] = (found[-1], why)
        if self.dir is not None and not self.consoles and self.att["ended"]:
            self._miss("console", None, "no console was saved with this run")

    def _miss(self, kind: str, node: str | None, why: str) -> None:
        self.missing.append(
            {"kind": kind, **({"node": node} if node else {}), "why": why}
        )

    def stopped_in(self) -> tuple[str, str] | None:
        """(suite, subtest) the run was in when it ended, from where the
        logs end: where a node panicked, else the last subtest to start
        that did not end."""
        for node, (at, _) in self.panics.items():
            for cut in reversed(self.scan(self.console_logs[node]).cuts):
                if cut.start <= at < cut.end:
                    return cut.suite, cut.test
        ends = [
            c
            for log in [*self.console_logs.values(), *self.suite_logs]
            if (c := self.scan(log).last_open())
        ]
        if not ends:
            return None
        last = max(ends, key=lambda c: c.epoch or 0)
        return last.suite, last.test

    # -- what the document says of the run

    def crashes(self) -> list[dict[str, Any]]:
        """Each node that crashed under the run, why, and its dump."""
        out = []
        nodes = dict.fromkeys([*(self.att.get("rebooted") or []), *self.panics])
        for node in nodes:
            files = {
                kind: [
                    x
                    for x in self.logs
                    if x["kind"] == kind and x["node"] == node
                ]
                for kind in ("crash_dmesg", "vmcore")
            }
            why = self.panics.get(node, (0, {}))[1]
            for log in files["crash_dmesg"] if not why else []:
                data = _bytes(self.root / log["path"])
                if found := crash_text.panics(data):
                    why = crash_text.describe(data, found[-1])
                    break
            crash: dict[str, Any] = {"node": node, **why}
            if not why:
                crash["why"] = "no panic in its console or kernel log"
            if files["crash_dmesg"]:
                crash["kernel_log"] = max(
                    files["crash_dmesg"], key=lambda x: x["size"]
                )["id"]
            if files["vmcore"]:
                crash["vmcore"] = files["vmcore"][-1]["id"]
            else:
                self._miss("vmcore", node, "no dump of it was saved")
            out.append(crash)
        return out

    def nodes(self) -> list[dict[str, Any]]:
        topo = (self.inputs.get("topology") or {}).get("nodes") or {}
        probed = self.inputs.get("nodes") or {}
        ymls = {x["node"]: x["path"] for x in self.logs if x["kind"] == "node"}
        out = []
        for name in self.node_names:
            t, p = topo.get(name) or {}, probed.get(name) or {}
            yml = _node_yml(self.root / ymls[name]) if name in ymls else {}
            node = {
                "name": name,
                "hostname": next(
                    (h for h, n in self.hosts.items() if n == name and h != n),
                    name,
                ),
                "roles": t.get("roles") or [],
                "target": t.get("os"),
                "variant": t.get("variant") or None,
                "distro": yml.get("distro"),
                "arch": yml.get("arch") or t.get("arch"),
                "kernel": p.get("kernel") or yml.get("kernel"),
                "lustre_version": p.get("lustre_version")
                or yml.get("lustre_version"),
                "lustre_commit": p.get("lustre_commit"),
                "fstype": yml.get("fstype") or self.inputs.get("backend"),
                "vcpus": t.get("vcpus"),
                "mem_mb": t.get("mem_mb"),
                "nids": yml.get("nids") or [],
                "targets": yml.get("targets") or [],
            }
            out.append(node)
        return out

    def entry(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """What the document says of the run; *rows* are its job's
        subtests."""
        att = self.att
        if att.get("collection_error"):
            self._miss("results", None, str(att["collection_error"]))
        elif att["ended"] and not any(
            x["kind"] == "results" for x in self.logs
        ):
            self._miss("results", None, "the run left none, or no copy of them")
        crashes = self.crashes()
        for crash in crashes:
            # Not always the CRASH one: a subtest can pass and the next
            # one hang on the dead node.
            for t in rows:
                if t["run"] == self.id and crash["node"] in t.get(
                    "crashed", ()
                ):
                    crash["subtest"] = t["name"]
        captured = self.dir and _load(self.dir / failure_capture.RECORD)
        if captured:
            self.missing += captured.get("missing") or []
        elif not any(x["kind"] == "debug_log" for x in self.logs) and any(
            t["run"] == self.id and t["status"] == "FAIL" for t in rows
        ):
            self._miss(
                "debug_log", None, f"not asked for ({failure_capture.OPTION})"
            )
        return {
            "id": self.id,
            "job": self.job.id,
            "attempt": att["n"],
            "test_set": self.tag,
            "machine": att["vm"],
            "dir": self.dir.relative_to(self.root).as_posix()
            if self.dir
            else None,
            "started": _when(att["started"]),
            "ended": _when(att["ended"]),
            "verdict": att["verdict"],
            "rc": att.get("rc"),
            "ltvm": self.inputs.get("ltvm"),
            "clock": (
                "timewarp" if att.get("timewarp_requested") else "ordinary"
            ),
            "crashes": crashes,
            "nodes": self.nodes(),
            "missing": self.missing,
        }

    # -- a subtest's logs

    def subtest_logs(
        self, suites: list[str], test: str, iteration: int, repeated: bool
    ) -> list[dict[str, Any]]:
        """Every log of one subtest: its own files, and its cuts of the
        suite's log and of each node's console.  *suites* are the names
        the logs may have it under."""
        out = []
        short = subname(test)
        for suite in suites:
            for log in self.by_test.get((suite, test), ()):
                if repeated and log["kind"] == "test_log":
                    # One file for all iterations of ONLY_REPEAT.
                    out.append(self._cut(log, suites, short, iteration))
                else:
                    out.append(log)
        for log in self.suite_logs:
            if (cut := self._cut(log, suites, short, iteration))["ranges"]:
                out.append(cut)
        for log in self.console_logs.values():
            out.append(self._cut(log, suites, short, iteration))
        return out

    def _cut(
        self, log: dict[str, Any], suites: list[str], short: str, iteration: int
    ) -> dict[str, Any]:
        cuts = self.scan(log)
        found: list[log_cuts.Cut] = []
        for suite in suites:
            if found := cuts.find(suite, short, iteration):
                break
        ranges = [[c.start, c.end] for c in found]
        again = f"#{iteration}" if iteration > 1 else ""
        out = {
            "id": f"{log['id']}#{suites[0]}.test_{short}{again}",
            "name": f"{suites[0]}.test_{short}.{log['name']}",
            "kind": log["kind"],
            "node": log["node"],
            "path": log["path"],
            "size": sum(b - a for a, b in ranges),
            "run": self.id,
            "ranges": ranges,
        }
        if any(c.open for c in found):
            out["open"] = True
        if log["kind"] == "console":
            if not found:
                out["why"] = "the node printed no line for this subtest"
            gap = self.consoles.get(log["node"], {}).get("gap_at")
            if gap is not None and any(a <= gap < b for a, b in ranges):
                out["left_out"] = log["left_out"]
        return out

    def epoch(
        self, suites: list[str], short: str, iteration: int
    ) -> int | None:
        for log in [*self.suite_logs, *self.console_logs.values()]:
            for suite in suites:
                for c in self.scan(log).find(suite, short, iteration):
                    if c.epoch:
                        return c.epoch
        return None

    def crashed_nodes(self, logs: list[dict[str, Any]]) -> list[str]:
        """The nodes that panicked within a subtest's cuts."""
        return [
            log["node"]
            for log in logs
            if log["kind"] == "console"
            and log["node"] in self.panics
            and any(
                a <= self.panics[log["node"]][0] < b
                for a, b in log.get("ranges") or ()
            )
        ]


def _bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _log(
    root: Path, path: Path, kind: str, size: int, node: str | None = None
) -> dict[str, Any]:
    rel = path.relative_to(root).as_posix()
    return {
        "id": rel,
        "name": path.name,
        "kind": kind,
        "node": node,
        "path": rel,
        "size": size,
    }


def _when(t: float | None) -> int | None:
    return None if t is None else round(t)


def _number(value: Any) -> int | None:
    try:
        return int(str(value))
    except ValueError:
        return None


# -- subtests


def _status(row: dict[str, Any], run: _Run) -> str:
    if row.get("status"):
        return str(row["status"])
    verdict = run.att["verdict"]
    if verdict is None:
        return "RUNNING"
    if run.panics or run.att.get("rebooted"):
        return "CRASH"
    return _ENDED.get(verdict, "UNFINISHED")


def _suites(row: dict[str, Any], job: Job, run: _Run) -> list[str]:
    """The suites the logs may have a result under, likeliest first."""
    inner = row.get("within")
    if not inner:
        return [row["suite"]]
    if job.outer:
        return [job.suite]
    # results.yml does not name the suite that ran inside a subtest,
    # which is nearly always named for it (sanity-dom's test_sanityn).
    others = {s for s, _ in run.by_test} | {
        s for log in run.suite_logs for s in run.scan(log).suites
    }
    named = subname(inner)
    return [named, *sorted(others - {named, row["suite"]})]


def _subtests(
    job: Job,
    runs: list[_Run],
    history: list[queue_summary.Result],
    last: dict[str, dict[str, Any]],
    missing: list[str],
) -> list[dict[str, Any]]:
    """The job's subtests in the order they ran, those of an attempt
    that a later one did over too."""
    label = suite_label(job)
    out: list[dict[str, Any]] = []
    last = dict(last)
    # Subtests a run stopped in that its results do not have.
    found: dict[str, dict[str, Any]] = {}
    for run in runs:
        mine = [r for r in history if r.attempt is run.att]
        for made in [r for r in mine if r.path is None]:
            # The row job_history makes up for an interrupted subtest,
            # which results.yml may have too, without a status.
            half = [
                r
                for r in mine
                if r.path and r.name == made.name and not r.row.get("status")
            ]
            if half:
                mine.remove(made)
                if last.get(made.name) is made.row:
                    last[made.name] = half[-1].row
        if job.outer:
            # One result over all its jobs, in the outer suite's set.
            mine = [r for r in mine if r.name != label]
        keys = [(r.row.get("within"), r.name) for r in mine]
        times = Counter(keys)
        seen: Counter[Any] = Counter()
        for r, key in zip(mine, keys, strict=True):
            seen[key] += 1
            out.append(
                _subtest(
                    run,
                    r.row,
                    _suites(r.row, job, run),
                    final=last.get(r.name) is r.row,
                    label=label,
                    iteration=seen[key] if times[key] > 1 else 0,
                )
            )
        if run.att["verdict"] in (None, "done", "skip") or any(
            not r.row.get("status") for r in mine
        ):
            continue
        stopped = run.stopped_in()
        if stopped and all(r.name != stopped[1] for r in mine):
            suite, short = stopped
            if short in found:
                found[short]["final"] = False
            found[short] = _subtest(
                run,
                {"suite": label, "name": f"test_{short}"},
                [suite],
                final=short not in last,
                label=label,
            )
            out.append(found[short])
    for short in missing:
        if short not in found:
            out.append(_row(f"test_{short}", "NOT_RUN"))
    return out


def _row(name: str, status: str, **more: Any) -> dict[str, Any]:
    """A subtest no run has a result of."""
    return {
        "name": name,
        "status": status,
        "duration": None,
        "return_code": None,
        "error": None,
        "run": None,
        "final": True,
        **more,
        "logs": [],
    }


def _subtest(
    run: _Run,
    row: dict[str, Any],
    suites: list[str],
    *,
    final: bool,
    label: str,
    iteration: int = 0,
) -> dict[str, Any]:
    name = row["name"]
    status = _status(row, run)
    logs = run.subtest_logs(suites, name, iteration or 1, iteration > 0)
    if status == "SKIP":
        # Left out by the run itself: no node has more than one line.
        logs = [x for x in logs if x.get("ranges") != []]
    crashed = run.crashed_nodes(logs)
    started = run.epoch(suites, subname(name), iteration or 1)
    # A quote is doubled in the YAML it comes from.
    error = str(row.get("error") or "").replace("''", "'")
    if crashed and not error:
        error = run.panics[crashed[0]][1]["line"]
    return {
        "name": name,
        "status": status,
        "duration": _number(row.get("duration")),
        "return_code": _number(row.get("return_code")),
        "error": error or None,
        "run": run.id,
        "final": final,
        **({"started": started} if started else {}),
        **({"iteration": iteration} if iteration else {}),
        **({"suite": row["suite"]} if row["suite"] != label else {}),
        **({"within": row["within"]} if row.get("within") else {}),
        **({"framework": True} if suite_require.is_framework(name) else {}),
        **({"crashed": crashed} if crashed else {}),
        "logs": logs,
    }


# -- test sets


def _new_set(tag: str, info: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": tag,
        "name": info["suite"],
        "env": info["env"],
        "shape": info["shape"],
        "status": "PASS",
        "duration": 0,
        "counts": {},
        "runs": [],
        "errors": [],
        "subtests": [],
    }


def _settle(
    test_set: dict[str, Any], pending: int, labels: set[str], alive: bool
) -> None:
    """The set's status, counts and time, from its subtests."""
    counts: Counter[str] = Counter()
    for t in test_set["subtests"]:
        if t["final"] and not (
            t.get("framework") and t["status"] in ("PASS", "SKIP")
        ):
            counts[t["status"]] += 1
        test_set["duration"] += (
            (t["duration"] or 0) if not t.get("within") else 0
        )
    if pending:
        counts["PENDING"] = pending
    test_set["counts"] = dict(counts)
    if labels & {"pending", "running"} or pending:
        test_set["status"] = "RUNNING" if alive else "UNFINISHED"
    elif test_set["errors"] or any(counts.get(s) for s in FAILED):
        test_set["status"] = "FAIL"
    elif labels and labels <= {"skip"}:
        test_set["status"] = "SKIP"


# -- the document


def _queue_state(root: Path) -> dict[str, Any]:
    state = _load(root / STATE)
    if state is None or not isinstance(state.get("jobs"), list):
        raise NoResults(f"{root / STATE} is not a queue's state")
    state["jobs"] = [Job.from_dict(j) for j in state["jobs"]]
    return state


def _run_state(root: Path) -> dict[str, Any]:
    """A suite run's directory as the state of a queue with one job, so
    that one reader does for both."""
    said = _load(root / STATUS) or {}
    rec = run_record.load(root) or {}
    results = suite_run.summarize(root)
    if not (said or rec or results["results_files"]):
        raise NoResults(
            f"{root} has neither a suite queue's {STATE} nor a suite run's "
            "results"
        )
    done = _read(root / "done")
    state = said.get("state") or ("done" if done else "died")
    rebooted = said.get("rebooted") or []
    suites = results["suites"]
    # A node can crash as the run ends, which leaves the run done.
    crashed = rebooted and state != "done"
    verdict = {"running": None}.get(state, "crash" if crashed else state)
    if verdict == "done" and suites:
        if all(s["status"] == "SKIP" for s in suites):
            verdict = "skip"
    ended = said.get("ended") or rec.get("written")
    if not ended:
        # An ltvm from before both: when the guest wrote its last file.
        ended = max(p.stat().st_mtime for p in root.iterdir())
    started = _number(_read(root / "started")) or ended
    run_id = said.get("run_id") or rec.get("run_id") or root.name
    requested = suite_require.load(root)
    att = {
        "n": 1,
        "vm": said.get("target") or rec.get("target"),
        "run_id": run_id,
        "dest": ".",
        "started": started,
        "ended": None if verdict is None else ended,
        "verdict": verdict,
        "rc": _number(said.get("rc", done.removeprefix("rc="))),
        "rebooted": rebooted,
    }
    if "timewarp" in results:
        att["timewarp_requested"] = True
    env = rec.get("env") or {}
    job = Job(
        id=run_id,
        suite=rec.get("suite") or (suites[0]["name"] if suites else "?"),
        env=[f"{k}={v}" for k, v in env.items() if not _OURS.match(k)],
        tests=requested["tests"] if requested else None,
        state="running" if verdict is None else "done",
        attempts=[att],
    )
    return {
        "config": {"timewarp": "timewarp" in results},
        "started": started,
        "finished": att["ended"],
        "fail_reasons": said.get("fail_reasons"),
        "vms": [],
        "jobs": [job],
    }


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _session_logs(root: Path) -> list[dict[str, Any]]:
    """A queue's own files, and those of each host's queue when it ran
    on several: its log, its state, and what ltvm said as it made each
    machine."""
    out = []
    paths: list[Path] = []
    for base in (root, *(root / "hosts").glob("*")):
        paths += [p for p in base.glob("*") if p.is_file()]
        for sub in ("vms", "mounts"):
            paths += [p for p in (base / sub).rglob("*") if p.is_file()]
    for p in sorted(paths):
        if p.name.startswith(".") or p.name == FILE:
            continue
        kind = "other"
        if p.name == queue_base.LOG:
            kind = "queue_log"
        elif p.parent.name == "vms":
            kind = "machine_log"
        elif p.name.startswith("console.") and p.suffix == ".log":
            kind = "console"
        try:
            out.append(_log(root, p, kind, p.stat().st_size))
        except OSError:
            continue
    return out


def _lustre(cfg: dict[str, Any], runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The tree and what the nodes ran of it: more than one build when
    servers and clients differ."""
    builds: dict[tuple[str, str | None], set[str]] = {}
    for run in runs:
        for n in run["nodes"]:
            if n["lustre_version"]:
                key = n["lustre_version"], n["lustre_commit"]
                builds.setdefault(key, set()).update(n["roles"])
    return {
        "tree": cfg.get("lustre_tree"),
        "builds": [
            {"version": v, "commit": c, "roles": sorted(roles)}
            for (v, c), roles in builds.items()
        ],
    }


def document(root: Path) -> dict[str, Any]:
    """The results of the suite queue or the suite run in *root*, from
    the files that are there now."""
    if not root.is_dir():
        raise NoResults(f"{root} is not a directory")
    queue = (root / STATE).is_file()
    state = _queue_state(root) if queue else _run_state(root)
    jobs: list[Job] = state["jobs"]
    cfg = state.get("config") or {}
    summary = queue_summary.summarize(root, state)
    finished = state.get("finished")
    alive = not finished and (not queue or queue_base.runner_alive(root))
    results = {j["id"]: j["result"] for j in summary["jobs"]}
    sets = {
        tag: _new_set(tag, info)
        for tag, info in zip(
            summary["suite_tags"], summary["suites"], strict=True
        )
    }
    labels: dict[str, set[str]] = {tag: set() for tag in sets}
    pending: Counter[str] = Counter()
    runs: list[dict[str, Any]] = []
    logs = _session_logs(root) if queue else []
    for job in jobs:
        tag = job.tag or job.suite
        into = sets[tag]
        history, last = queue_summary.job_history(root, job)
        missing = queue_summary.not_run(job, last)
        mine = [_Run(root, job, att, tag) for att in job.attempts]
        rows = _subtests(job, mine, history, last, missing)
        into["subtests"] += rows
        for run in mine:
            into["runs"].append(run.id)
            runs.append(run.entry(rows))
            logs += run.logs
            if run.att.get("uncollected_failure"):
                into["errors"].append(
                    {
                        "run": run.id,
                        "error": f"exited with rc={run.att.get('rc')}, and "
                        "its results could not be collected",
                    }
                )
        into["errors"] += [
            {
                "run": str(att["run_id"]),
                "error": f"ended with: {att['verdict']}, in no known subtest",
            }
            for att in queue_summary.in_no_subtest(job, history)
        ]
        label = results[job.id]
        if alive and job.state == "running" and not job.attempts:
            label = "pending"  # its machine is being made
        labels[tag].add(label)
        if label in ("pending", "running"):
            pending[tag] += len([t for t in job.tests or [] if t not in last])
        elif label not in ("pass", "skip", "fail"):
            into["errors"].append(
                {
                    "run": mine[-1].id if mine else None,
                    "error": f"job {job.id} ended with: {label}",
                }
            )
    for x in cfg.get("header_exclusions") or ():
        name = x["subtest"]
        sets[x["tag"]]["subtests"].append(
            _row(
                f"test_{name}" if name != "(suite)" else name,
                x["status"],
                error=x["reason"],
            )
        )
    for o in summary.get("nested") or ():
        if alive and o["status"] == "not run":
            pending[o["tag"]] += 1
        else:
            _outer(sets, o, jobs)
    for tag, test_set in sets.items():
        _settle(test_set, pending[tag], labels[tag], alive)
    total: Counter[str] = Counter()
    for test_set in sets.values():
        total.update(test_set["counts"])
    reasons = (
        summary["fail_reasons"]
        if state.get("fail_reasons") is None
        else state["fail_reasons"]
    )
    inputs = next((r for r in runs if r["nodes"]), None)
    node = inputs["nodes"][0] if inputs else {}
    fstype = "zfs" if cfg.get("zfs") else "ldiskfs"
    return {
        "schema": SCHEMA,
        "generated": int(time.time()),
        "session": {
            "id": root.resolve().name if queue else jobs[0].id,
            "kind": "queue" if queue else "run",
            "status": (
                "RUNNING"
                if alive
                else "UNFINISHED"
                if not finished
                else "FAIL"
                if reasons
                else "PASS"
            ),
            "fail_reasons": [] if alive else reasons,
            "started": _when(state.get("started")),
            "ended": _when(finished),
            "counts": dict(total),
            "ltvm": next((r["ltvm"] for r in runs if r["ltvm"]), None),
            "target": cfg.get("target") or node.get("target"),
            "kernel": cfg.get("kernel") or node.get("kernel"),
            "fstype": fstype if queue else node.get("fstype"),
            "clock": "timewarp" if cfg.get("timewarp") else "ordinary",
            "lustre": _lustre(cfg, runs),
        },
        "test_sets": list(sets.values()),
        "runs": runs,
        "logs": logs,
    }


def _outer(
    sets: dict[str, dict[str, Any]],
    o: dict[str, Any],
    jobs: list[Job],
) -> None:
    """The subtest that ran a suite the queue cut into jobs: one result
    over all of them, in the set of the suite it belongs to."""
    inner = [j.tag or j.suite for j in jobs if j.id in o["jobs"]]
    row = _row(
        f"test_{o['subtest']}",
        "NOT_RUN" if o["status"] == "not run" else o["status"],
        error=o["error"] or None,
        duration=o["duration"],
        inner_test_set=inner[0],
    )
    sets[o["tag"]]["subtests"].append(row)


# -- on disk


def write(root: Path) -> dict[str, Any] | None:
    """Write results.json.  Never raises: the results it describes are
    there without it, and document() can be asked again."""
    try:
        doc = document(root)
        tmp = root / f".{FILE}.tmp"
        tmp.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
        os.replace(tmp, root / FILE)
    except Exception as e:  # noqa: BLE001 - it must not cost the results
        print(f"warning: no {FILE} in {root}: {e!r}", file=sys.stderr)
        return None
    return doc


def note_status(root: Path, **said: Any) -> None:
    """Keep what ltvm last knew of a suite run: its state and exit
    status, which its results alone do not say."""
    try:
        (root / STATUS).write_text(json.dumps(said, indent=1) + "\n")
    except OSError:
        pass


def load(root: Path) -> dict[str, Any]:
    """The document for *root*: the one written when the session ended,
    or, where there is none or the session has gone on, a new one."""
    kept = _load(root / FILE)
    if kept and kept.get("schema") != SCHEMA:
        kept = None
    if kept:
        state = _load(root / STATE) or _load(root / STATUS)
        ended = (state or {}).get("finished", (state or {}).get("ended"))
        if state is None or _when(ended) == kept["session"]["ended"]:
            return kept
    return document(root)


def read_log(root: Path, log: dict[str, Any]) -> Iterator[bytes]:
    """The text of a log of the document, or of a cut."""
    path = (root / log["path"]).resolve()
    if not path.is_relative_to(root.resolve()):
        raise NoResults(f"{log['path']} is outside {root}")
    with gzip.open(path) if path.suffix == ".gz" else open(path, "rb") as f:
        for start, end in log.get("ranges", [[0, None]]):
            f.seek(start)
            left = end - start if end is not None else None
            while left is None or left > 0:
                size = 1 << 20 if left is None else min(left, 1 << 20)
                try:
                    chunk = f.read1(size)
                except EOFError:  # A capture that was cut short.
                    break
                if not chunk:
                    break
                yield chunk
                if left is not None:
                    left -= len(chunk)
