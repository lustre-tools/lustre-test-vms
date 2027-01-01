"""One verdict on a run, whoever waits for it: the same events under
`suite run --wait`, a suite queue (bisect's too, which is one) and the
flake farm.  suite_watch.Watch decides; where a command asks it for
something else, the table below says what and when."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import queue_base, suite_run, suite_watch
from ltvm_pkg import suite_flake as sf
from ltvm_pkg.queue_attempts import Attempts
from ltvm_pkg.suite_run import RunStatus, SuiteTarget, Unreachable
from tests.test_suite_queue import FakeOps, _job, _queue

CLIENT, SERVER = "m1-c1", "m1-oss1"
CURRENT = "== sanity test 1: x =="


class Scene:
    """A cluster's run on a fake clock: what each look finds from AT on."""

    AT = 100

    def __init__(self, env: list[str], **then: Any) -> None:
        self.now = 0.0
        self.env = env
        self.then = then

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def happened(self) -> bool:
        return self.now >= self.then.get("at", self.AT)

    def query(self, *a: Any, **kw: Any) -> list[RunStatus]:
        then = self.then if self.happened() else {}
        if then.get("client_silent"):
            raise Unreachable(f"{CLIENT}: no answer")
        if then.get("forgotten"):
            return []
        found = {"state": "running", "current": CURRENT, "test_started": 1}
        return [RunStatus("r1", **{**found, **then.get("look", {})})]

    def reports(self, watch: suite_watch.Watch) -> list[str]:
        if not self.happened():
            return []
        watch.panicked |= set(self.then.get("panicked", ()))
        return list(self.then.get("reports", ()))

    def gone(self) -> list[str]:
        return list(self.then.get("gone", ())) if self.happened() else []


@pytest.fixture
def play(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str, Scene], tuple[str, list[str], float]]:
    """Wait for a scene's run as a command does.  Returns its verdict, the
    nodes that it says crashed, and how long after the event it came."""
    monkeypatch.setattr(suite_watch, "usual_seconds", lambda suite, test: 10.0)

    def suite_run_wait(scene: Scene) -> tuple[str, list[str]]:
        dest = tmp_path / "run"
        monkeypatch.setattr(
            suite_run,
            "time",
            SimpleNamespace(
                monotonic=lambda: scene.now,
                time=lambda: scene.now,
                strftime=lambda f: "",
            ),
        )
        monkeypatch.setattr(suite_run, "query", scene.query)
        monkeypatch.setattr(
            suite_run, "_pause", lambda t, rid, s: scene.sleep(s)
        )
        monkeypatch.setattr(
            suite_run, "collect", lambda *a, **kw: dest.mkdir(exist_ok=True)
        )
        monkeypatch.setattr(suite_run.run_record, "write", lambda *a: None)
        monkeypatch.setattr(suite_run.run_console, "save", lambda *a: {})
        monkeypatch.setattr(
            "ltvm_pkg.failure_capture.capture", lambda *a, **kw: {}
        )
        dest.mkdir()
        t = SuiteTarget("m1", "cluster", CLIENT, [CLIENT, SERVER])
        watch = suite_watch.Watch(
            t.nodes, "sanity", env=scene.env, clock=lambda: scene.now
        )
        try:
            suite_run._wait_and_collect(t, "r1", None, True, dest, watch=watch)
        except SystemExit:
            return "vanished", []
        said = json.loads((dest / "status.json").read_text())
        died_of_it = said["state"] == "died" and said["rebooted"]
        return "crash" if died_of_it else said["state"], said["rebooted"]

    def queue(scene: Scene) -> tuple[str, list[str]]:
        ends: list[str] = []
        job = _job("sanity", ["1"], 60)
        job.env = scene.env
        ops = FakeOps({})
        q = _queue(tmp_path, [job], ops, job_timeout=10_000)
        monkeypatch.setattr(queue_base, "now", lambda: scene.now)
        q.sleep = scene.sleep
        job.attempts = [{"run_id": "r1", "started": 0.0, "vm": "m1"}]
        monkeypatch.setattr(ops, "wait", lambda vm, rid, s: scene.sleep(s))
        monkeypatch.setattr(
            ops, "status", lambda *a: next(iter(scene.query()), None)
        )
        monkeypatch.setattr(ops, "nodes_down", lambda vm: scene.gone())
        collector = SimpleNamespace(
            finish_attempt=lambda vm, job, verdict, *a: ends.append(verdict)
        )
        Attempts(q, q.mounts, collector).follow("m1", job)  # type: ignore[arg-type]
        return ends[0], job.attempts[0].get("rebooted", [])

    def mount(scene: Scene) -> tuple[str, list[str]]:
        """A queue's mount for a snapshot, which has no verdict of its
        own: it is there or not, and the log says why not."""
        ops = FakeOps({})
        q = _queue(tmp_path, [job := _job("sanity", ["1"], 60)], ops)
        monkeypatch.setattr(queue_base, "now", lambda: scene.now)
        q.sleep = scene.sleep
        for name, does in {
            "mount": lambda *a: None,
            "nodes": lambda *a: [CLIENT, SERVER],
            "wait": lambda vm, rid, s: scene.sleep(s),
            "status": lambda *a: next(iter(scene.query()), None),
            "nodes_down": lambda vm: scene.gone(),
            "collect": lambda *a: True,
        }.items():
            monkeypatch.setattr(ops, name, does)
        if q.mounts.mount_for_snapshot("m1", job, "r1") is not None:
            return "done", []
        said = (tmp_path / queue_base.LOG).read_text()
        end, _, why = said.partition("the mount ")[2].partition(": ")
        return end, [SERVER] if f"{SERVER} crashed" in why else []

    def flake(scene: Scene) -> tuple[str, list[str]]:
        monkeypatch.setattr(sf, "now", lambda: scene.now)
        monkeypatch.setattr(sf, "time", SimpleNamespace(sleep=scene.sleep))
        ops = SimpleNamespace(
            wait=lambda vm, rid, s: scene.sleep(s),
            status=lambda *a: next(iter(scene.query()), None),
            nodes_down=lambda vm: scene.gone(),
        )
        farm = sf.Farm(tmp_path, {"config": {}, "workers": {"m1": {}}}, ops=ops)
        t = SuiteTarget("m1", "cluster", CLIENT, [CLIENT, SERVER])
        watch = farm.watch("m1", t, "sanity", scene.env)
        status, stopped, end = farm.follow("m1", t, "r1", watch)
        return end.verdict, [] if end.verdict == "lost" else list(end.nodes)

    def run(command: str, scene: Scene) -> tuple[str, list[str], float]:
        monkeypatch.setattr(
            suite_watch.Watch, "reports", lambda watch: scene.reports(watch)
        )
        how = {
            "suite run": suite_run_wait,
            "queue": queue,
            "flake": flake,
            "mount": mount,
        }
        verdict, crashed = how[command](scene)
        return verdict, crashed, scene.now - scene.then.get("at", scene.AT)

    return run


SOON = (0, 130)
# Ten minutes, and the looks around them.
TEN_MINUTES = (590, 880)
HALF_AN_HOUR = (1690, 1950)
ENDED = {"look": {"state": "done", "rc": 0}}
SILENT_SERVER = {"look": {"unreachable": [SERVER]}}

EVENTS: dict[str, tuple[dict[str, Any], str, list[str], Any]] = {
    "ends": (ENDED, "done", [], SOON),
    "gone without an exit status": (
        {"look": {"state": "died"}},
        "died",
        [],
        SOON,
    ),
    "the guest has no record of it": (
        {"forgotten": True},
        "vanished",
        [],
        SOON,
    ),
    "its client does not answer": (
        {"client_silent": True},
        "lost",
        [],
        TEN_MINUTES,
    ),
    "a server does not answer": (SILENT_SERVER, "lost", [], TEN_MINUTES),
    "a server's QEMU is gone": (
        {**SILENT_SERVER, "gone": [SERVER]},
        "lost",
        [],
        # A person may start the VM of a `suite run` again.
        {"suite run": TEN_MINUTES, "queue": SOON, "flake": SOON},
    ),
    "the test cut a server's power": (
        {"look": {"unreachable": [SERVER], "powered": [SERVER]}},
        "timeout",
        [],
        HALF_AN_HOUR,
    ),
    "a server panics and stays down": (
        {**SILENT_SERVER, "panicked": [SERVER]},
        "crash",
        [SERVER],
        # The farm waits for the dump.
        {"suite run": SOON, "queue": SOON, "flake": TEN_MINUTES},
    ),
    "a server panicked and is back": (
        {"look": {"rebooted": [SERVER]}, "panicked": [SERVER]},
        "crash",
        [SERVER],
        SOON,
    ),
    "the client crashed and is back": (
        {"look": {"state": "died", "rebooted": [CLIENT]}},
        "crash",
        [CLIENT],
        SOON,
    ),
    "a server crashes as the run ends": (
        {"look": {"state": "done", "rc": 0, "rebooted": [SERVER]}},
        "done",
        [SERVER],
        SOON,
    ),
    "a server's console has a panic as the run ends": (
        {**ENDED, "panicked": [SERVER]},
        "done",
        [SERVER],
        {"suite run": SOON, "queue": SOON, "flake": TEN_MINUTES},
    ),
    "a subtest hangs": ({}, "timeout", [], HALF_AN_HOUR),
    "a subtest hangs on a blocked task": (
        {"reports": ["m1-oss1: task x blocked for over 120s"]},
        "timeout",
        [],
        (190, 460),
    ),
}


@pytest.mark.parametrize("command", ["suite run", "queue", "flake"])
@pytest.mark.parametrize("event", EVENTS)
def test_the_same_event_has_the_same_verdict(
    play: Any, command: str, event: str
) -> None:
    then, verdict, crashed, when = EVENTS[event]
    got, nodes, after = play(command, Scene([], **then))
    assert (got, nodes) == (verdict, crashed)
    low, high = when[command] if isinstance(when, dict) else when
    assert low <= after <= high


@pytest.mark.parametrize("command", ["suite run", "queue", "flake"])
def test_a_run_asked_to_go_on_for_an_hour(play: Any, command: str) -> None:
    scene = Scene(["DURATION=3600"], **ENDED, at=3650)
    assert play(command, scene)[:2] == ("done", [])


@pytest.mark.parametrize(
    "event",
    [
        "ends",
        "its client does not answer",
        "a server does not answer",
        "a server's QEMU is gone",
        "a server panics and stays down",
        "a server crashes as the run ends",
    ],
)
def test_a_queues_mount_is_judged_alike(play: Any, event: str) -> None:
    then, verdict, crashed, when = EVENTS[event]
    got, nodes, after = play("mount", Scene([], **then))
    assert (got, nodes) == (verdict, crashed)
    low, high = when["queue"] if isinstance(when, dict) else when
    assert low <= after <= high
