"""Results directories as a run leaves them, for the tests of what reads
them: the framework's lines and files as test-framework.sh and yaml.sh
write them (banner(), log(), run_one_logged(), yml_*()), with a console
per node."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from ltvm_pkg import queue_summary, suite_results
from ltvm_pkg.queue_job import read_state

EPOCH = 1798690800
_EQUALS = "=" * 56
# What a server prints as it dies in an assertion.
LBUG = """\
LustreError: 4411:0:(osd_handler.c:1889:osd_trans_start()) ASSERTION( oh->ot_handle ) failed:
LustreError: 4411:0:(osd_handler.c:1889:osd_trans_start()) LBUG
CPU: 1 PID: 4411 Comm: ll_ost00_002 Kdump: loaded Tainted: G OE 5.14.0 #1
Call Trace:
 dump_stack_lvl+0x34/0x48
 lbug_with_loc+0x3f/0x70 [libcfs]
 osd_trans_start+0x6a1/0x6b0 [osd_ldiskfs]
Kernel panic - not syncing: LBUG
CPU: 1 PID: 4411 Comm: ll_ost00_002 Kdump: loaded Tainted: G OE 5.14.0 #1
"""


def text_of(root: Path, log: dict[str, Any]) -> str:
    """A log of the document as a consumer without ltvm would read it."""
    data = (root / log["path"]).read_bytes()
    if "ranges" in log:
        data = b"".join(data[a:b] for a, b in log["ranges"])
    return data.decode()


def agrees(root: Path) -> None:
    """The results document of the queue in *root* counts what its
    summary.json does."""
    state = read_state(root / "queue.json")
    summary = queue_summary.summarize(root, state)
    doc = suite_results.document(root)
    if state.get("finished"):
        assert doc["session"]["fail_reasons"] == summary["fail_reasons"]
        assert (doc["session"]["status"] == "PASS") == (
            summary["result"] == "pass"
        )
    assert [s["id"] for s in doc["test_sets"]] == summary["suite_tags"]
    for s, info in zip(doc["test_sets"], summary["suites"], strict=True):
        got = Counter(s["counts"])
        # A failed run without results is in the set's errors: no
        # subtest is known to have failed.
        lost = [e for e in s["errors"] if "not be collected" in e["error"]]
        assert (got["PASS"], got["FAIL"] + len(lost), got["SKIP"]) == (
            info["pass"],
            info["fail"],
            info["skip"],
        )
        ended = ("CRASH", "TIMEOUT", "ABORT", "UNFINISHED", "NOT_RUN")
        assert (
            sum(got[x] for x in ended) == info["unfinished"] + info["not_run"]
        )


class Attempt:
    """One run in *dest*, from its launch.  The first of *nodes* runs
    the suite; *hosts* are the guests' names where they differ."""

    def __init__(
        self,
        dest: Path,
        run_id: str,
        nodes: list[str],
        suite: str = "sanity",
        hosts: dict[str, str] | None = None,
    ) -> None:
        self.dest, self.run_id, self.nodes = dest, run_id, nodes
        self.suite, self.hosts = suite, hosts or {}
        self.logdir = dest / "logs" / "2026-12-31" / "120000"
        self.logdir.mkdir(parents=True)
        self.consoles = {n: f"ltvm: suite run {run_id}\n" for n in nodes}
        self.log = ""
        self.rows = ""
        self.now = EPOCH
        self.iterations: dict[str, int] = {}
        self.mute: set[str] = set()
        self.say(
            f"-----============= acceptance-small: {suite} "
            "============----- Thu Dec 31 12:00:00 UTC 2026"
        )
        self.begin_suite(suite)

    def host(self, node: str) -> str:
        return self.hosts.get(node, node)

    def begin_suite(self, name: str) -> None:
        self.rows += (
            f"-\n        name: {name}\n        description: {name} {name}\n"
            "        submission: Thu Dec 31 12:00:00 UTC 2026\n"
            "        report_version: 2\n        SubTests:\n"
        )

    def say(self, line: str) -> None:
        """The framework's log(): the suite's log, and lctl mark on
        every node."""
        self.log += line + "\n"
        for n in self.nodes:
            if n not in self.mute:
                self.print(n, f"Lustre: DEBUG MARKER: {line.lstrip()}")

    def print(self, node: str, text: str) -> None:
        for line in text.splitlines():
            self.consoles[node] += (
                f"[{self.now - EPOCH + 60:5}.000001] {line}\r\n"
            )

    def stamp(self) -> str:
        return f"12:00:00 ({self.now})"

    def step(self, name: str, status: str | None = "PASS") -> None:
        """The suite's setup or cleanup; without a status it does not
        come back."""
        self.say(f"=== {self.suite}: start {name} {self.stamp()} ===")
        self.row(f"test_{name}")
        if status:
            self.say(f"=== {self.suite}: finish {name} {self.stamp()} ===")
            self.end_row(status, 2)

    def row(self, name: str) -> None:
        self.rows += f"        -\n            name: {name}\n"

    def end_row(
        self, status: str, took: int, rc: int = 0, err: str = ""
    ) -> None:
        self.rows += (
            f"            status: {status}\n            duration: {took}\n"
            f"            return_code: {rc}\n            error:"
            + (" '" + err.replace("'", "''") + "'" if err else "")
            + "\n"
        )

    def start_test(self, name: str, suite: str = "") -> None:
        n = self.iterations[name] = self.iterations.get(name, 0) + 1
        again = f" (repeat {n}/3 iter, 0/ min)" if n > 1 else ""
        msg = f"== {suite or self.suite} test {name}: what {name} does{again} "
        self.row(f"test_{name}")
        before = len(self.log)
        self.log += "\n"
        self.say(f"{msg}{_EQUALS[len(msg) :]}== {self.stamp()}")
        self.log += f"running {name}\n"
        for node in self.nodes:
            self.print(node, f"Lustre: work of {name} on {self.host(node)}")
        self._test_log = (name, suite or self.suite, before)

    def test(
        self,
        name: str,
        status: str = "PASS",
        error: str = "",
        took: int = 3,
        suite: str = "",
        logs: tuple[str, ...] = (),
    ) -> None:
        self.start_test(name, suite)
        self.now += took
        of = suite or self.suite
        if status == "FAIL":
            self.log += f" {of} test_{name}: @@@@@@ FAIL: {error} \n"
        elif status == "SKIP":
            self.say(f" SKIP: {of} test_{name} {error}")
        path = self.logdir / (
            f"{of}.test_{name}.test_log.{self.host(self.nodes[0])}.log"
        )
        with open(path, "a") as f:
            f.write(self.log[self._test_log[2] :].lstrip("\n"))
        if status == "FAIL":
            for node in self.nodes:
                for kind in ("dmesg", "debug_log", *logs):
                    (
                        self.logdir / f"{of}.test_{name}.{kind}."
                        f"{self.host(node)}.{self.now}.log"
                    ).write_text(f"{kind} of {name} on {node}\n")
        self.log += f"{status} {name} ({took}s)\n"
        self.end_row(status, took, 1 if status == "FAIL" else 0, error)

    def excluded(self, name: str) -> None:
        """A subtest the run leaves out: no banner, and no log."""
        why = f"skipping excluded test {name}"
        self.say(f" SKIP: {self.suite} test_{name} {why}")
        self.row(f"test_{name}")
        self.end_row("SKIP", 0, 0, why)

    def finish(self, status: str = "PASS", rc: int = 0) -> None:
        """The suite and auster end."""
        took = self.now - EPOCH
        msg = f"== {self.suite} test complete, duration {took} sec "
        self.say(f"{msg}{_EQUALS[len(msg) :]}== {self.stamp()}")
        self.rows += f"        duration: {took}\n        status: {status}\n"
        (self.dest / "done").write_text(f"rc={rc}\n")

    def crash(self, node: str, text: str = LBUG) -> None:
        self.print(node, text)
        self.print(node, "Linux version 5.14.0 (root@build) #1 SMP")
        crash = self.dest / "crash" / "2026-12-31-12:00:05"
        if len(self.nodes) > 1:
            crash = self.dest / node / "crash" / "2026-12-31-12:00:05"
        crash.mkdir(parents=True)
        (crash / "vmcore").write_bytes(b"KDUMP   " * 64)
        (crash / "vmcore-dmesg.txt").write_text(text)

    def write(self, consoles: bool = True, results: bool = True) -> None:
        host = self.host(self.nodes[0])
        (self.dest / "started").write_text(f"{EPOCH}\n")
        (self.dest / "out").write_text(self.log)
        (self.logdir / f"{self.suite}.suite_log.{host}.log").write_text(
            self.log
        )
        if results:
            (self.logdir / "results.yml").write_text("Tests:\n" + self.rows)
        for i, node in enumerate(self.nodes):
            (self.logdir / f"node.{self.host(node)}.yml").write_text(
                _node_yml(self.host(node), i)
            )
        (self.dest / "inputs.json").write_text(
            json.dumps(
                {
                    "run_id": self.run_id,
                    "ltvm": "0.5.1",
                    "suite": self.suite,
                    "backend": "ldiskfs",
                    "env": {"DEBUG_SIZE": "20"},
                    "topology": {
                        "exec_node": self.nodes[0],
                        "nodes": {
                            n: {
                                "os": "rocky9",
                                "mem_mb": 1792,
                                "vcpus": 4,
                                "roles": ["client"] if i == 0 else ["oss"],
                            }
                            for i, n in enumerate(self.nodes)
                        },
                    },
                    "nodes": {
                        n: {
                            "kernel": "5.14.0-lustre",
                            "lustre_version": "2.17.61_1_gabc",
                            "lustre_commit": "abc",
                        }
                        for n in self.nodes
                    },
                }
            )
        )
        if consoles:
            record = {}
            for node, text in self.consoles.items():
                name = f"console.{node}.log"
                (self.dest / name).write_bytes(text.encode())
                record[node] = {
                    "file": name,
                    "hostname": self.host(node),
                    "from": "launch",
                    "bytes": len(text),
                }
            (self.dest / "console.json").write_text(
                json.dumps({"nodes": record})
            )


def _node_yml(host: str, i: int) -> str:
    return f"""\
Build:
    lbats_build_id: 7
    architecture: x86_64
    os: GNU/Linux
    os_distribution: Rocky 9.7
    version: 2.17.61_1_gabc
    build: 2.17.61_1_gabc
    kernel_version: 5.14.0-lustre
    file_system: ldiskfs

Node:
    node_name: {host}
    mem_size: 1753000 kB
    architecture: x86_64
    networks:
        - tcp
    nids:
        - 192.168.101.{i + 2}@tcp

LustreEntities:
-
    node_type: {"Client 1" if i == 0 else f"OST {i}"}
    node_name: {host}
"""


def job(
    name: str,
    tests: list[str] | None,
    attempts: list[dict[str, Any]],
    **more: Any,
) -> dict[str, Any]:
    return {
        "id": name,
        "suite": "sanity",
        "env": [],
        "tag": "sanity",
        "shape": "single",
        "kind": "single",
        "tests": tests,
        "only": tests,
        "est": 60,
        "state": "done",
        "vm": None,
        "attempts": attempts,
        **more,
    }


def attempt(
    run: Attempt, root: Path, verdict: str | None, n: int = 1, **more: Any
) -> dict[str, Any]:
    return {
        "n": n,
        "vm": run.nodes[0],
        "shape": "single",
        "run_id": run.run_id,
        "only": None,
        "started": EPOCH,
        "ended": None if verdict is None else run.now,
        "verdict": verdict,
        "rc": 0 if verdict == "done" else None,
        "dest": run.dest.relative_to(root).as_posix(),
        **more,
    }


def queue(
    root: Path, jobs: list[dict[str, Any]], **more: Any
) -> dict[str, Any]:
    """Write queue.json for *jobs*, a finished queue unless told."""
    state = {
        "version": 1,
        "config": {
            "target": "rocky9",
            "kernel": None,
            "lustre_tree": "/src",
            "prefix": "q",
            "max_vms": 2,
        },
        "jobs": jobs,
        "vms": [],
        "started": EPOCH,
        "finished": EPOCH + 600,
        **more,
    }
    (root / "queue.json").write_text(json.dumps(state))
    (root / "queue.log").write_text("12:00:00 q1: creating\n")
    return state
