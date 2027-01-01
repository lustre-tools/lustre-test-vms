"""suite_flake: the flake farm, with ltvm, the guest and QEMU replaced.

The Farm runs its workers against FakeOps (create, deploy, destroy and
collect) and a scripted Guest standing in for suite_run's start, wait,
query and ssh, and for suite_capture's capture, freeze, thaw and dump.
No VM, ssh, QMP or ltvm child is touched.  The guest-side shell
(kill_command) runs against a scratch directory."""

from __future__ import annotations

import argparse
import errno
import functools
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from ltvm_pkg import host_dump, queue_base, queue_ops, suite_run
from ltvm_pkg import suite_flake as sf
from ltvm_pkg.flake_stats import Tally
from ltvm_pkg.queue_job import Job
from ltvm_pkg.suite_run import RunStatus, SuiteTarget, Unreachable
from tests.ltvm_script import load_ltvm
from tests.test_suite_plan import results_yml

RID = "flake-0001-120000"


@functools.cache
def _parser() -> argparse.ArgumentParser:
    mod = load_ltvm()
    parser: argparse.ArgumentParser = mod.build_parser()
    return parser


def _args(*argv: str) -> argparse.Namespace:
    """`ltvm suite flake ARGV` as the real parser reads it."""
    return _parser().parse_args(["suite", "flake", *argv])


def _cfg(tmp_path: Path, *argv: str) -> dict[str, Any]:
    args = _args("sanity", "56x", "--lustre-tree", str(tmp_path), *argv)
    return sf.config_from_args(args, tmp_path / "farm")


def _row(name: str, status: str | None, error: str = "") -> dict[str, Any]:
    """One entry as batch_rows() returns it: auster's test_ name."""
    row: dict[str, Any] = {"suite": "sanity", "name": f"test_{name}"}
    if status is not None:
        row.update(status=status, duration="3", return_code="0", error=error)
    return row


def _done(rc: int | None = 0, **kw: Any) -> RunStatus:
    return RunStatus(RID, "done", rc=rc, **kw)


def _write_results(dest: Path, rows: list[tuple[str, str, int]]) -> Path:
    """A results.yml where auster -d leaves it: logs/<date>/<time>/."""
    d = dest / "logs" / "2026-12-17" / "120000"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "results.yml"
    p.write_text(results_yml("sanity", rows, "Thu Dec 17 12:00:00 UTC 2026"))
    return p


# -- judge -------------------------------------------------------------------


class TestJudge:
    def test_a_passing_batch(self) -> None:
        rows = [_row("56x", "PASS") for _ in range(3)]
        out = sf.judge(rows, _done(0))
        assert out["kind"] == "pass"
        assert len(out["iterations"]) == 3
        assert out["failed"] == []
        assert "reason" not in out

    def test_a_fail_is_a_failure(self) -> None:
        rows = [
            _row("56x", "PASS"),
            _row("56x", "PASS"),
            _row("56x", "FAIL", "boom"),
        ]
        out = sf.judge(rows, _done(sf.STOP_NOW_RC))
        assert out["kind"] == "failure"
        assert len(out["iterations"]) == 3
        assert len(out["failed"]) == 1
        f = out["failed"][0]
        assert f["subtest"].endswith("56x")
        assert (f["status"], f["error"]) == ("FAIL", "boom")

    def test_a_reboot_is_a_crash_whatever_the_rows_say(self) -> None:
        rows = [_row("56x", "PASS")]
        out = sf.judge(rows, _done(0), crashed=["n2"])
        assert out["kind"] == "crash"
        assert out["nodes"] == ["n2"]
        rows.append(_row("56x", "FAIL"))
        assert sf.judge(rows, _done(1), crashed=["n2"])["kind"] == "crash"

    def test_a_run_that_died_is_infra(self) -> None:
        out = sf.judge([_row("56x", "PASS")], RunStatus(RID, "died"))
        assert out["kind"] == "infra"
        assert out["reason"] == "run died"

    def test_a_lost_run_is_infra(self) -> None:
        out = sf.judge([], None)
        assert out["kind"] == "infra"
        assert out["reason"] == "run lost"
        assert out["iterations"] == []

    def test_a_bare_framework_step_failing_is_infra(self) -> None:
        rows = [
            {"suite": "sanity", "name": "setup", "status": "FAIL"},
            _row("56x", "PASS"),
        ]
        out = sf.judge(rows, _done(1))
        assert out["kind"] == "infra"
        assert out["reason"].startswith("framework step failed: setup FAIL")

    def test_a_framework_step_failing_is_infra(self) -> None:
        rows = [_row("setup", "FAIL", "mount failed")]
        out = sf.judge(rows, _done(1))
        assert out["kind"] == "infra"
        assert "setup" in out["reason"]
        assert out["failed"] == []

    def test_framework_passes_are_not_iterations(self) -> None:
        rows = [
            _row("setup", "PASS"),
            _row("56x", "PASS"),
            _row("cleanup", "PASS"),
        ]
        out = sf.judge(rows, _done(0))
        assert out["kind"] == "pass"
        assert len(out["iterations"]) == 1

    def test_a_subtest_named_as_a_framework_step(self) -> None:
        """run_test test_setup runs test_test_setup."""
        rows = [_row("setup", "PASS"), _row("test_setup", "FAIL")]
        out = sf.judge(rows, _done(1), ["test_setup"])
        assert out["kind"] == "failure"
        assert [r["name"] for r in out["iterations"]] == ["test_setup"]

    def test_only_skips_is_skipped(self) -> None:
        rows = [_row("56x", "SKIP", "no feature") for _ in range(2)]
        out = sf.judge(rows, _done(0))
        assert out["kind"] == "skipped"
        assert out["failed"] == []

    def test_rc_with_no_subtest_run_is_infra(self) -> None:
        out = sf.judge([], _done(1))
        assert out["kind"] == "infra"
        assert out["reason"] == "suite rc=1, no subtest ran"
        # Skips alone do not hide a failed suite either.
        out = sf.judge([_row("56x", "SKIP")], _done(2))
        assert out["kind"] == "infra"
        assert out["reason"] == "suite rc=2, no subtest ran"

    def test_no_result_at_all_is_infra(self) -> None:
        out = sf.judge([], _done(0))
        assert out["kind"] == "infra"
        assert out["reason"] == "no subtest result"

    def test_passes_with_a_bad_rc_are_infra(self) -> None:
        out = sf.judge([_row("56x", "PASS")], _done(4))
        assert out["kind"] == "infra"
        assert out["reason"] == "suite rc=4"

    def test_an_unfinished_entry_is_not_an_iteration(self) -> None:
        rows = [_row("56x", "PASS"), _row("56x", None)]
        out = sf.judge(rows, _done(0))
        assert out["kind"] == "pass"
        assert len(out["iterations"]) == 1


class TestSelection:
    def test_stop_list(self) -> None:
        suite = ["27", "27a", "27Ca", "28", "56aB", "60a", "270a"]
        assert sf.stop_list(["56x"], suite) == "56x"
        got = sf.stop_list(["27", "60a"], suite).split(",")
        assert got[:4] == ["27", "60a", "27a", "27b"]
        assert got[-2:] == ["27zz", "27Ca"]
        assert len(got) == 2 + 26 + 26 * 26 + 1

    def test_stop_list_of_names_that_no_reader_finds(self) -> None:
        assert sf.stop_list(["56x", "60a"], []) == "56x,60a"
        got = sf.stop_list(["56"], []).split(",")
        assert got[:3] == ["56", "56a", "56b"]
        assert "56z" in got and "56aa" in got and "56zz" in got
        assert len(got) == 1 + 26 + 26 * 26
        assert all(x.startswith("56") for x in got)

    @pytest.mark.parametrize(
        ("name", "subtests", "want"),
        [
            ("56x", ["56x"], True),
            ("56", ["56"], True),
            ("56b", ["56"], True),
            ("56ab", ["56"], True),
            ("27Ca", ["27"], True),
            ("56aB", ["56"], True),
            ("560", ["56"], False),
            ("57", ["56"], False),
            ("56xa", ["56x"], False),
            ("56b", ["56a", "56b"], True),
        ],
    )
    def test_selected(self, name: str, subtests: list[str], want: bool) -> None:
        assert sf.selected(name, subtests) is want

    @pytest.mark.parametrize(
        ("subtests", "known", "number"),
        [
            (["56x"], [], 1),
            (["56x"], ["56x", "27a"], 1),
            (["56x", "60a"], ["56x"], 2),
            (["27"], [], 1),
            (["27"], ["27", "27a", "27Ca", "270"], 3),
            (["27", "27a", "60"], ["27a", "27b"], 3),
        ],
    )
    def test_number_of(
        self, subtests: list[str], known: list[str], number: int
    ) -> None:
        assert sf.number_of(subtests, known) == number

    def test_judge_ignores_rows_not_selected(self) -> None:
        # sanity-compr's test_sanity logs the inner suite's subtests.
        rows = [_row("1", "FAIL"), _row("2", "PASS"), _row("sanity", "PASS")]
        out = sf.judge(rows, _done(0), ["sanity"])
        assert out["kind"] == "pass"
        assert [r["name"] for r in out["iterations"]] == ["sanity"]
        assert sf.judge(rows, _done(0))["kind"] == "failure"


# -- batch_rows ----------------------------------------------------------------


class TestBatchRows:
    def test_each_iteration_is_a_row(self, tmp_path: Path) -> None:
        """ONLY_REPEAT writes one entry per iteration, under one name."""
        _write_results(
            tmp_path,
            [
                ("setup", "PASS", 20),
                ("56x", "PASS", 3),
                ("56y", "PASS", 4),
                ("56x", "PASS", 5),
                ("56y", "PASS", 6),
                ("56x", "FAIL", 7),
            ],
        )
        rows = sf.batch_rows(tmp_path)
        assert all(r["suite"] == "sanity" for r in rows)
        x = [r for r in rows if r["name"].endswith("56x")]
        assert [r["status"] for r in x] == ["PASS", "PASS", "FAIL"]
        assert [sf._duration(r) for r in x] == [3.0, 5.0, 7.0]
        y = [r for r in rows if r["name"].endswith("56y")]
        assert len(y) == 2
        out = sf.judge(x + y, _done(sf.STOP_NOW_RC))
        assert out["kind"] == "failure"
        assert len(out["iterations"]) == 5

    def test_no_results_no_rows(self, tmp_path: Path) -> None:
        assert sf.batch_rows(tmp_path / "missing") == []
        assert sf.batch_rows(tmp_path) == []

    def test_a_killed_suite_leaves_an_entry_without_status(
        self, tmp_path: Path
    ) -> None:
        p = _write_results(tmp_path, [("56x", "PASS", 3)])
        p.write_text(p.read_text() + "        -\n            name: test_56x\n")
        rows = sf.batch_rows(tmp_path)
        assert [r.get("status") for r in rows] == ["PASS", None]
        assert len(sf.judge(rows, _done(0))["iterations"]) == 1

    def test_a_collected_batch_counts_only_the_subtest(
        self, tmp_path: Path
    ) -> None:
        _write_results(
            tmp_path,
            [("setup", "PASS", 20), ("56x", "PASS", 3), ("56x", "PASS", 3)],
        )
        out = sf.judge(sf.batch_rows(tmp_path), _done(0))
        assert len(out["iterations"]) == 2
        t = Tally()
        for r in out["iterations"]:
            t.add_iteration(r["name"], r["status"], sf._duration(r))
        assert len(t.by_subtest) == 1


# -- the guest-side shell ------------------------------------------------------

_needs_procps = pytest.mark.skipif(
    not all(shutil.which(c) for c in ("bash", "ps", "pkill", "setsid")),
    reason="needs bash, ps, pkill and setsid",
)


def _sh(cmd: str, prefix: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", prefix + cmd],
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.fixture
def guest_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "suite"
    monkeypatch.setattr(suite_run, "SUITE_ROOT", str(root))
    (root / RID).mkdir(parents=True)
    return root / RID


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@_needs_procps
class TestKillCommand:
    # The command's 3 s grace, shortened.
    FAST = "sleep() { command sleep 0.2; }\n"

    def _start(self, d: Path) -> subprocess.Popen[bytes]:
        run_sh = d / "run.sh"
        run_sh.write_text(
            f"echo $$ > {d}/pid\nsleep 60\nsleep 60\necho rc=$? > {d}/done\n"
        )
        proc = subprocess.Popen(["setsid", "bash", str(run_sh)])
        for _ in range(100):
            if (d / "pid").exists() and (d / "pid").read_text().strip():
                break
            time.sleep(0.05)
        return proc

    @pytest.mark.host_tools("pkill")
    def test_stops_the_run_and_leaves_a_done_file(
        self, guest_root: Path
    ) -> None:
        proc = self._start(guest_root)
        try:
            r = _sh(suite_run.kill_command(RID), self.FAST)
            assert r.returncode == 0, r.stderr
            assert proc.wait(timeout=10) != 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        assert (guest_root / "done").read_text().strip() == "rc=stopped"
        # The probe reads it as a finished run, so the farm's wait ends.
        probe = _sh(suite_run.probe_script(RID))
        now, _, runs = suite_run.parse_probe(probe.stdout)
        assert suite_run.classify(runs[0], now, {}).state == "done"

    def test_a_finished_run_keeps_its_done(self, guest_root: Path) -> None:
        dead = subprocess.Popen(["true"])
        dead.wait()
        (guest_root / "pid").write_text(f"{dead.pid}\n")
        (guest_root / "done").write_text("rc=0\n")
        r = _sh(suite_run.kill_command(RID), self.FAST)
        assert r.returncode == 0, r.stderr
        assert (guest_root / "done").read_text() == "rc=0\n"

    def test_a_dead_run_without_done_gets_one(self, guest_root: Path) -> None:
        dead = subprocess.Popen(["true"])
        dead.wait()
        (guest_root / "pid").write_text(f"{dead.pid}\n")
        _sh(suite_run.kill_command(RID), self.FAST)
        assert (guest_root / "done").exists()


# -- options -------------------------------------------------------------------


class TestParseSubtests:
    def test_lists_commas_and_prefixes(self) -> None:
        got = sf.parse_subtests(["56x", "test_56y,57", " 56x  60a "])
        assert got == ["56x", "56y", "57", "60a"]

    def test_empty(self) -> None:
        assert sf.parse_subtests([]) == []
        assert sf.parse_subtests([" , "]) == []

    @pytest.mark.parametrize("bad", ["56-x", "56x;rm", "a/b"])
    def test_a_bad_name_dies(self, bad: str) -> None:
        with pytest.raises(SystemExit):
            sf.parse_subtests([bad])


class TestConfig:
    def test_single_is_the_default(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path)
        assert cfg["shape"] == "single"
        assert cfg["shapes"]["single"]["kind"] == "single"
        assert cfg["prefix"] == sf.DEFAULT_PREFIX
        assert cfg["subtests"] == ["56x"]
        assert cfg["suite"] == "sanity"
        assert cfg["rule"] == {
            "failures": 1,
            "iterations": None,
            "seconds": None,
        }
        assert cfg["batch"] == sf.DEFAULT_BATCH
        assert cfg["batch_minutes"] == sf.DEFAULT_BATCH_MINUTES
        assert cfg["pause"] is True and cfg["dump"] is None
        assert cfg["owner"] == f"suite-flake:{tmp_path / 'farm'}"
        assert "default_shape" not in cfg

    def test_cluster(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path, "--shape", "cluster")
        assert cfg["shape"] == "cluster"
        assert queue_ops.Ops(cfg, tmp_path).is_cluster(cfg["shape"])

    def test_a_preset(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path, "--shape", "ipv6")
        assert cfg["shape"] == "ipv6"
        assert cfg["shapes"]["ipv6"]["kind"] == "cluster"
        assert cfg["shapes"]["ipv6"]["ipv6"]

    def test_a_spec(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path, "--shape", "cluster:clients=1,servers=combined")
        assert cfg["shape"] == "farm"
        farm = cfg["shapes"]["farm"]
        assert farm["kind"] == "cluster"
        assert farm["clients"] == 1
        assert farm["servers"] == "combined"

    def test_queue_args_map_the_shape(self, tmp_path: Path) -> None:
        a = _args("sanity", "56x", "--shape", "cluster:clients=1")
        ns = sf._queue_args(a)
        assert ns.shape == ["farm=cluster:clients=1"]
        assert ns.default_shape == "farm"
        assert ns.prefix == sf.DEFAULT_PREFIX
        ns = sf._queue_args(_args("sanity", "56x", "--shape", "cluster"))
        assert (ns.shape, ns.default_shape) == ([], "cluster")

    @pytest.mark.parametrize("bad", ["bogus", "huge:clients=1"])
    def test_a_bad_shape_dies(self, tmp_path: Path, bad: str) -> None:
        with pytest.raises(SystemExit):
            _cfg(tmp_path, "--shape", bad)

    @pytest.mark.parametrize(
        "assign", ["ONLY_REPEAT=5", "ONLY_MINUTES=1", "ONLY=56y", "EXCEPT=1"]
    )
    def test_the_farms_own_env_is_refused(
        self, tmp_path: Path, assign: str
    ) -> None:
        with pytest.raises(SystemExit):
            _cfg(tmp_path, "--env", assign)

    def test_other_env_passes(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path, "--env", "SHARED_KEY=true")
        assert cfg["env"] == ["SHARED_KEY=true"]

    def test_failures_0_alone_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            _cfg(tmp_path, "--failures", "0")

    def test_failures_0_with_a_cap(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path, "--failures", "0", "--iterations", "100")
        assert cfg["rule"]["failures"] is None
        assert cfg["rule"]["iterations"] == 100
        cfg = _cfg(tmp_path, "--failures", "0", "--time", "30")
        assert cfg["rule"]["seconds"] == 1800

    def test_batch_0_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            _cfg(tmp_path, "--batch", "0")

    def test_a_tree_or_on_is_needed(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            sf.config_from_args(_args("sanity", "56x"), tmp_path)
        cfg = sf.config_from_args(
            _args("sanity", "56x", "--on", "vm1"), tmp_path
        )
        assert "lustre_tree" not in cfg

    def test_no_subtest_dies(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            sf.config_from_args(
                _args("sanity", "--lustre-tree", str(tmp_path)), tmp_path
            )

    @pytest.mark.parametrize("bad", ["0", "1", "1.5", "-0.2"])
    def test_a_bad_confidence_dies(self, tmp_path: Path, bad: str) -> None:
        with pytest.raises(SystemExit):
            _cfg(tmp_path, "--confidence", bad)

    def test_hang_minutes(self, tmp_path: Path) -> None:
        assert _cfg(tmp_path)["hang_minutes"] is None
        assert _cfg(tmp_path, "--hang-minutes", "0")["hang_minutes"] == 0
        with pytest.raises(SystemExit):
            _cfg(tmp_path, "--hang-minutes", "-1")

    def test_machine_names(self, tmp_path: Path) -> None:
        cfg = _cfg(tmp_path)
        assert sf.machine_names(cfg, False, 2) == ["ltvmf1", "ltvmf2"]
        assert sf.machine_names(cfg, True, 1) == ["ltvmf-cl1"]


class TestCheckOn:
    @pytest.fixture
    def machines(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clusters = {"cl1": ["cl1-mds1", "cl1-c1"], "cl2": ["cl2-mds1"]}
        vms = {"vm1", "cl1-c1", "cl1-mds1", "cl2-mds1"}

        def cl_load(name: str) -> Any:
            if name not in clusters:
                raise suite_run.ClusterNotFound(name)
            nodes = [SimpleNamespace(name=n) for n in clusters[name]]
            return SimpleNamespace(
                get_nodes=lambda: nodes, local_node=lambda: nodes[0]
            )

        def vm_load(name: str) -> Any:
            if name not in vms:
                raise suite_run.VMNotFound(name)
            return SimpleNamespace(name=name)

        monkeypatch.setattr(
            suite_run, "ClusterInfo", SimpleNamespace(load=cl_load)
        )
        monkeypatch.setattr(suite_run, "VMInfo", SimpleNamespace(load=vm_load))
        monkeypatch.setattr(suite_run, "require_free", lambda *a: None)

    def test_kinds(self, machines: None) -> None:
        assert sf._check_on(["cl1", "vm1", "cl2"], "sanity", []) == {
            "cl1": "cluster",
            "vm1": "single",
            "cl2": "cluster",
        }

    @pytest.mark.parametrize(
        "names", [["cl1", "cl1-c1"], ["cl1-mds1", "cl1"], ["nope"]]
    )
    def test_overlap_or_unknown_dies(
        self, machines: None, names: list[str]
    ) -> None:
        with pytest.raises(SystemExit):
            sf._check_on(names, "sanity", [])


# -- the farm, with a scripted guest ------------------------------------------


class Guest:
    """The machines' guests.  Each machine plays a list of batch
    scripts, one per start; with none left a batch runs until killed.
    A script is a dict:

    - pass: every subtest passes ONLY_REPEAT times, rc 0
    - rows: [(subtest, status, seconds)] and rc
    - rebooted: nodes that rebooted under the run
    - hang: runs until the farm kills it
    - lost: the machine's QEMU goes at start
    - server_lost: the QEMU of a node other than the run's goes at
      start; the run itself hangs, waiting on it
    - silent: ssh stops answering at start, QEMU still up
    - start_error: start raises
    - after: a machine whose first start this one waits for
    - ends_on_kill: runs until the farm sends a stop, then ends on its
      own with its rows and rc (it had stopped at a failure meanwhile)
    - current: the run's last `== suite test` line
    """

    def __init__(self, nodes_per: int = 1) -> None:
        self.lock = threading.Lock()
        self.nodes_per = nodes_per
        self.scripts: dict[str, list[dict[str, Any]]] = {}
        self.runs: dict[tuple[str, str], dict[str, Any]] = {}
        self.starts: list[dict[str, Any]] = []
        self.started: dict[str, threading.Event] = {}
        self.ssh: list[tuple[str, str]] = []
        self.node_machine: dict[str, str] = {}
        self.down: set[str] = set()
        self.silent: set[str] = set()
        self.killed: set[tuple[str, str]] = set()
        self.collected: list[tuple[str, str, Path, bool]] = []
        self.captures: list[tuple[str, Path]] = []
        self.frozen: list[list[str]] = []
        self.thawed: list[list[str]] = []
        self.dumps: list[tuple[str, Path, str]] = []
        self.freeze_result = "paused"
        self.pids: dict[str, int] = {}
        self.kill_fail = 0
        self.ended: set[tuple[str, str]] = set()
        self.capture_error: Exception | None = None
        self.collect_error: Exception | None = None
        self.farm: sf.Farm | None = None
        # The suite's subtests as its script on the guest has them.
        self.listed: list[str] | None = None

    def nodes(self, m: str) -> list[str]:
        if self.nodes_per == 1:
            ns = [m]
        else:
            ns = [f"{m}-n{i}" for i in range(1, self.nodes_per + 1)]
        for n in ns:
            self.node_machine[n] = m
        return ns

    def target(self, m: str) -> SuiteTarget:
        ns = self.nodes(m)
        kind = "vm" if len(ns) == 1 else "cluster"
        return SuiteTarget(m, kind, ns[-1], ns)

    def _event(self, m: str) -> threading.Event:
        with self.lock:
            return self.started.setdefault(m, threading.Event())

    # suite_run
    def start(
        self,
        t: SuiteTarget,
        run_id: str,
        suite: str,
        options: suite_run.RunOptions,
    ) -> None:
        kw = vars(options)
        with self.lock:
            left = self.scripts.get(t.name) or []
            script = left.pop(0) if left else {"hang": True}
        if script.get("after"):
            assert self._event(script["after"]).wait(10)
        if script.get("start_error"):
            raise RuntimeError("could not start")
        repeat = next(
            int(e.split("=", 1)[1])
            for e in kw["env"]
            if e.startswith("ONLY_REPEAT=")
        )
        with self.lock:
            self.starts.append(
                {
                    "machine": t.name,
                    "run_id": run_id,
                    "suite": suite,
                    "repeat": repeat,
                    **kw,
                }
            )
            self.runs[(t.name, run_id)] = {
                **script,
                "repeat": repeat,
                "only": kw["only"].split(),
            }
            if script.get("lost"):
                self.down.update(t.nodes)
            if script.get("server_lost"):
                self.down.update(n for n in t.nodes if n != t.exec_node)
            if script.get("silent"):
                self.silent.add(t.name)
        self._event(t.name).set()

    def _gone(self, t: SuiteTarget) -> bool:
        with self.lock:
            return t.exec_node in self.down or t.name in self.silent

    def wait_for(
        self, t: SuiteTarget, run_id: str, seconds: int, **kw: Any
    ) -> None:
        time.sleep(0.002)
        if self._gone(t):
            raise Unreachable(f"{t.exec_node}: no answer")

    def query(
        self, t: SuiteTarget, run_id: str | None = None, **kw: Any
    ) -> list[RunStatus]:
        assert run_id is not None
        if self._gone(t):
            raise Unreachable(f"{t.exec_node}: probe failed")
        with self.lock:
            r = self.runs[(t.name, run_id)]
            killed = (t.name, run_id) in self.killed
            ended = (t.name, run_id) in self.ended
        cur = r.get("current", "")
        if killed:
            # kill_command's rc=stopped, which _int reads as None.
            return [RunStatus(run_id, "done", rc=None, current=cur)]
        if r.get("server_lost"):
            with self.lock:
                gone = [n for n in t.nodes if n in self.down]
            return [RunStatus(run_id, "running", current=cur, unreachable=gone)]
        if r.get("hang") or (r.get("ends_on_kill") and not ended):
            return [RunStatus(run_id, "running", current=cur)]
        return [
            RunStatus(
                run_id,
                "done",
                rc=r.get("rc", 0),
                current=cur,
                rebooted=list(r.get("rebooted", [])),
            )
        ]

    def ssh_(
        self, node: str, command: str, *, stdin: str | None = None, **kw: Any
    ) -> subprocess.CompletedProcess[str]:
        with self.lock:
            self.ssh.append((node, command))
            m = self.node_machine[node]
            if "pkill" in command:
                if self.kill_fail > 0:
                    self.kill_fail -= 1
                    return subprocess.CompletedProcess(["ssh"], 255, "", "")
                for mm, rid in self.runs:
                    if mm == m and rid in command:
                        if self.runs[(mm, rid)].get("ends_on_kill"):
                            self.ended.add((mm, rid))
                        else:
                            self.killed.add((mm, rid))
        return subprocess.CompletedProcess(["ssh"], 0, "2 0\n", "")

    def rows(self, m: str, run_id: str) -> list[tuple[str, str, int]]:
        r = self.runs[(m, run_id)]
        if "rows" in r:
            out: list[tuple[str, str, int]] = r["rows"]
            return out
        if r.get("pass"):
            return [
                (s, "PASS", 3) for _ in range(r["repeat"]) for s in r["only"]
            ]
        return []

    def collect(
        self,
        t: SuiteTarget,
        run_id: str,
        dest: Path,
        debug: bool = False,
        timeout: float | None = None,
    ) -> None:
        with self.lock:
            self.collected.append((t.name, run_id, dest, debug))
        if self.collect_error is not None:
            raise self.collect_error
        dest.mkdir(parents=True, exist_ok=True)

    def vm(self, node: str) -> SimpleNamespace:
        return SimpleNamespace(name=node, pid=self.pids.get(node, 1000))

    # suite_capture
    def capture_node(
        self, node: str, dest: Path, timeout: int = 300, since: float = 0
    ) -> dict[str, Any]:
        with self.lock:
            self.captures.append((node, dest))
        self._let_the_farm_see_the_stop()
        if self.capture_error is not None:
            raise self.capture_error
        return {"node": node, "dest": str(dest), "files": {}, "errors": {}}

    def _let_the_farm_see_the_stop(self) -> None:
        """A real capture takes seconds, so the runner's check() sees the
        stop rule met before the worker asks for a replacement: wait for
        that here, as the instant fake would otherwise race it."""
        farm = self.farm
        if farm is None:
            return
        for _ in range(400):
            want = sf.flake_stats.stop_reason(farm.rule, farm.total(), 0)
            if farm.stopping or want is None:
                return
            time.sleep(0.005)

    def freeze(self, nodes: list[str]) -> dict[str, str]:
        with self.lock:
            self.frozen.append(list(nodes))
        return {n: self.freeze_result for n in nodes}

    def thaw(self, nodes: list[str]) -> dict[str, str]:
        with self.lock:
            self.thawed.append(list(nodes))
        return {n: "running" for n in nodes}

    def dump_memory(
        self, node: str, path: Path, fmt: str = "elf", timeout: float = 1800
    ) -> dict[str, Any]:
        with self.lock:
            self.dumps.append((node, path, fmt))
        return {
            "node": node,
            "path": str(path),
            "format": fmt,
            "bytes": 4096,
            "errors": {},
        }


class FakeOps(queue_ops.Ops):
    """Machines that exist once created, and a collect that writes the
    guest's scripted results.yml."""

    def __init__(self, cfg: dict[str, Any], fdir: Path, guest: Guest) -> None:
        super().__init__(cfg, fdir)
        self.guest = guest
        self.lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []
        self.vms: set[str] = set()
        self.foreign: set[str] = set()
        self.fail_destroy: set[str] = set()
        # create converges on a machine another owner made meanwhile.
        self.taken: set[str] = set()

    def _call(self, what: str, name: str) -> None:
        with self.lock:
            self.calls.append((what, name))

    def create(self, name: str, shape: str = "single") -> bool:
        self._call("create", name)
        if name in self.taken:
            self.foreign.add(name)
            return True
        self.vms.add(name)
        with self.guest.lock:
            self.guest.down -= set(self.guest.nodes(name))
            self.guest.silent.discard(name)
        return True

    def deploy(self, name: str, shape: str = "single") -> bool:
        self._call("deploy", name)
        return True

    def destroy(self, name: str, shape: str = "single") -> bool:
        self._call("destroy", name)
        if name in self.fail_destroy:
            return False
        self.vms.discard(name)
        return True

    def owned(self, name: str, shape: str = "single") -> bool | None:
        if name in self.foreign:
            return False
        return True if name in self.vms else None

    def _t(self, name: str) -> SuiteTarget:
        return self.guest.target(name)

    def collect(
        self, vm: str, run_id: str, dest: Path, timeout: float | None = None
    ) -> bool:
        self._call("collect", vm)
        rows = self.guest.rows(vm, run_id)
        dest.mkdir(parents=True, exist_ok=True)
        if rows:
            _write_results(dest, rows)
        return True

    def did(self, what: str, name: str) -> int:
        with self.lock:
            return self.calls.count((what, name))


@pytest.fixture
def guest(monkeypatch: pytest.MonkeyPatch) -> Guest:
    g = Guest()
    monkeypatch.setattr(suite_run, "start", g.start)
    monkeypatch.setattr(suite_run, "wait_for", g.wait_for)
    monkeypatch.setattr(suite_run, "query", g.query)
    monkeypatch.setattr(suite_run, "_ssh", g.ssh_)
    monkeypatch.setattr(suite_run, "collect", g.collect)
    monkeypatch.setattr(
        suite_run, "deployed_subtests", lambda t, suite: g.listed
    )
    monkeypatch.setattr(sf.suite_capture, "capture_node", g.capture_node)
    monkeypatch.setattr(sf.suite_capture, "freeze", g.freeze)
    monkeypatch.setattr(sf.suite_capture, "thaw", g.thaw)
    monkeypatch.setattr(sf.suite_capture, "dump_memory", g.dump_memory)
    # nodes_down: a node is down when the guest says its QEMU is gone.
    monkeypatch.setattr(suite_run, "VMInfo", SimpleNamespace(load=g.vm))
    monkeypatch.setattr(sf.suite_capture, "VMInfo", SimpleNamespace(load=g.vm))
    monkeypatch.setattr(
        suite_run, "is_running", lambda vm: vm.name not in g.down
    )
    monkeypatch.setattr(
        sf,
        "time",
        SimpleNamespace(
            time=time.time,
            strftime=time.strftime,
            monotonic=time.monotonic,
            sleep=lambda s: time.sleep(min(s, 0.005)),
        ),
    )
    monkeypatch.setattr(sf, "WAIT_WINDOW", 0)
    return g


def _farm(
    tmp_path: Path,
    guest: Guest,
    *argv: str,
    names: list[str] | None = None,
    adopted: bool = False,
) -> tuple[sf.Farm, FakeOps]:
    fdir = tmp_path / "farm"
    fdir.mkdir()
    cfg = _cfg(tmp_path, *argv)
    names = names or sf.machine_names(cfg, False, cfg["workers"])
    state = {
        "version": 1,
        "config": cfg,
        "started": sf.now(),
        "workers": {
            n: {
                "state": "pending",
                "adopted": adopted,
                "tally": Tally().to_dict(),
                "batches": 0,
            }
            for n in names
        },
        "events": [],
    }
    ops = FakeOps(cfg, fdir, guest)
    farm = sf.Farm(fdir, state, ops)
    guest.farm = farm
    return farm, ops


def _run(farm: sf.Farm) -> int:
    """Farm.run in a thread, so a hang fails the test instead of the
    session."""
    out: list[int] = []
    th = threading.Thread(target=lambda: out.append(farm.run()), daemon=True)
    th.start()
    th.join(30)
    if th.is_alive():
        farm.request_stop("test timed out", kill=True)
        th.join(5)
        pytest.fail("the farm did not end")
    return out[0]


def _no_worker_error(farm: sf.Farm) -> None:
    for name, w in farm.state["workers"].items():
        assert "error" not in w, (name, w["error"])


FAIL_BATCH = {
    "rows": [("56x", "PASS", 3), ("56x", "FAIL", 4)],
    "rc": sf.STOP_NOW_RC,
}


class TestFarm:
    def test_a_failure_freezes_and_stops_the_farm(
        self,
        tmp_path: Path,
        guest: Guest,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        guest.nodes_per = 2
        guest.scripts = {
            "ltvmf1": [{"pass": True}, {**FAIL_BATCH, "after": "ltvmf2"}],
            "ltvmf2": [{"hang": True}],
        }
        farm, ops = _farm(tmp_path, guest, "--batch", "3", "--dump")
        fdir = farm.fdir
        assert _run(farm) == sf.EXIT_OK
        _no_worker_error(farm)
        st = farm.state
        assert st["stop_reason"] == "failures"

        # The failing machine: frozen with its evidence, kept.
        w1 = st["workers"]["ltvmf1"]
        assert w1["state"] == sf.FROZEN
        assert w1["batches"] == 2
        t1 = Tally.from_dict(w1["tally"])
        assert (t1.iterations, t1.failures, t1.infra) == (5, 1, 0)
        assert ops.did("destroy", "ltvmf1") == 0
        assert not w1.get("destroyed")
        nodes = ["ltvmf1-n1", "ltvmf1-n2"]
        frozen = fdir / "frozen" / "ltvmf1"
        assert guest.captures == [(n, frozen / n) for n in nodes]
        assert guest.frozen == [nodes]
        assert guest.dumps == [(n, frozen / n / "vmcore", "elf") for n in nodes]
        fail_run = [s for s in guest.starts if s["machine"] == "ltvmf1"][1]
        assert guest.collected == [
            ("ltvmf1", fail_run["run_id"], frozen / "auster", True)
        ]
        info = w1["frozen"]
        assert info["kind"] == "failure"
        assert info["nodes"] == nodes
        assert info["run_id"] == fail_run["run_id"]
        assert [f["status"] for f in info["failed"]] == ["FAIL"]

        # The other machine: its run stopped, its machine destroyed.
        w2 = st["workers"]["ltvmf2"]
        assert w2["state"] == sf.DONE
        assert w2["destroyed"] is True
        assert ops.did("destroy", "ltvmf2") == 1
        assert Tally.from_dict(w2["tally"]).infra == 0
        run2 = next(s for s in guest.starts if s["machine"] == "ltvmf2")
        kills = [(n, c) for n, c in guest.ssh if "pkill" in c]
        assert kills == [("ltvmf2-n2", suite_run.kill_command(run2["run_id"]))]

        # What each batch asked auster for.
        one = [s for s in guest.starts if s["machine"] == "ltvmf1"]
        assert [s["reuse"] for s in one] == [False, True]
        for s in guest.starts:
            assert s["suite"] == "sanity"
            assert s["only"] == "56x" and s["stop_on_error"] == "56x"
            assert s["keep_mounted"] is True
            assert "ONLY_REPEAT=3" in s["env"]
            assert f"ONLY_MINUTES={sf.DEFAULT_BATCH_MINUTES}" in s["env"]

        assert [e["kind"] for e in st["events"]] == ["failure"]
        on_disk = json.loads((fdir / sf.STATE).read_text())
        assert on_disk["workers"]["ltvmf1"]["state"] == sf.FROZEN

        summary = json.loads((fdir / sf.SUMMARY).read_text())
        assert summary["state"] == "ended"
        assert summary["stop_reason"] == "failures"
        assert summary["total"]["iterations"] == 5
        assert summary["total"]["reproductions"] == 1
        assert summary["infra_events"] == []
        [f] = summary["frozen"]
        assert f["machine"] == "ltvmf1" and f["paused"] is True
        assert f["dumps"] == {n: str(frozen / n / "vmcore") for n in nodes}

        out = capsys.readouterr().out
        assert "FROZEN ltvmf1 (" in out and "56x FAIL" in out
        assert f"evidence in {frozen}" in out
        assert f"ltvm suite flake --thaw {fdir}, then ssh ltvmf1-n2" in out
        assert f"vmcore of ltvmf1-n2: {frozen / 'ltvmf1-n2' / 'vmcore'}" in out
        assert f"release: ltvm suite flake --release {fdir}" in out
        assert "infrastructure trouble" not in out

    @pytest.mark.parametrize(
        ("space", "ends", "paused", "on_disk"),
        [
            # Gone with the first batch.  farm.json does not have the
            # nodes, so they are not paused.
            ("comes back", sf.EXIT_OK, False, sf.FROZEN),
            ("stays away", sf.EXIT_ERROR, False, sf.RUNNING),
            # Gone with the evidence, after farm.json had the nodes.
            ("goes late", sf.EXIT_ERROR, True, sf.CAPTURING),
        ],
    )
    def test_a_full_filesystem_does_not_end_it(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        space: str,
        ends: int,
        paused: bool,
        on_disk: str,
    ) -> None:
        real = os.replace
        full = threading.Event()

        def replace(src: Any, dst: Any, **kw: Any) -> None:
            if full.is_set():
                raise OSError(errno.ENOSPC, "No space left on device")
            real(src, dst, **kw)

        def start(*a: Any) -> None:
            if space != "goes late":
                full.set()
            guest.start(*a)

        def capture(*a: Any, **kw: Any) -> dict[str, Any]:
            if space == "comes back":
                full.clear()
            else:
                full.set()
            return guest.capture_node(*a, **kw)

        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(suite_run, "start", start)
        monkeypatch.setattr(sf.suite_capture, "capture_node", capture)
        guest.scripts = {"on1": [{"pass": True}, FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, names=["on1"], adopted=True)
        assert _run(farm) == ends
        w = farm.state["workers"]["on1"]
        assert w["state"] == sf.FROZEN
        assert guest.frozen == ([["on1"]] if paused else [])
        assert ("pause" in w["frozen"]["errors"]) is not paused
        out, err = capsys.readouterr()
        assert out.count(f"cannot write {farm.fdir / sf.STATE}") == 1
        assert "FROZEN on1" in out
        assert (f"{sf.STATE} written again" in out) is (ends == sf.EXIT_OK)
        assert ("Machines still there: on1 (frozen)" in err) is (
            ends == sf.EXIT_ERROR
        )
        assert not list(farm.fdir.glob(".*.tmp"))
        state = json.loads((farm.fdir / sf.STATE).read_text())
        assert state["workers"]["on1"]["state"] == on_disk

        # A paused machine can be thawed, whatever farm.json has.
        full.clear()
        (farm.fdir / queue_base.LOCK).touch()
        assert sf.cmd_status(str(farm.fdir), False) == sf.EXIT_OK
        assert ("--thaw" in capsys.readouterr().out) is paused
        assert sf.cmd_release(str(farm.fdir), False) == sf.EXIT_OK
        assert guest.thawed == (
            [["on1"]] if on_disk in (sf.FROZEN, sf.CAPTURING) else []
        )

    def test_it_does_not_start_without_its_state(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def full(*a: Any) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "replace", full)
        farm, ops = _farm(tmp_path, guest, names=["on1"], adopted=True)
        assert _run(farm) == sf.EXIT_ERROR
        assert guest.starts == [] and ops.calls == []
        out = capsys.readouterr().out
        assert f"cannot write {farm.fdir / sf.STATE}" in out
        assert "farm: not started" in out

    @pytest.mark.parametrize("broken", ["the file", "the output"])
    def test_a_log_error_does_not_lose_the_machine(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        broken: str,
    ) -> None:
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")

        def start(*a: Any) -> None:
            if broken == "the file":
                (farm.fdir / sf.LOG).unlink()
                (farm.fdir / sf.LOG).mkdir()
            guest.start(*a)

        def say(line: str, stream: Any) -> None:
            if threading.current_thread().name == "ltvmf1" and guest.starts:
                raise OSError(errno.EIO, "Input/output error")

        if broken == "the output":
            monkeypatch.setattr(farm.files, "_say", say)
        monkeypatch.setattr(suite_run, "start", start)
        monkeypatch.setattr(threading, "excepthook", lambda args: None)
        assert _run(farm) == sf.EXIT_OK
        assert guest.frozen == [["ltvmf1"]]
        assert ops.did("destroy", "ltvmf1") == 0
        on_disk = json.loads((farm.fdir / sf.STATE).read_text())
        w = on_disk["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        assert w["frozen"]["paused"] == {"ltvmf1": "paused"}
        assert ("error" in w) is (broken == "the output")
        if broken == "the file":
            assert capsys.readouterr().err.count("cannot write") == 1

    def test_a_state_error_does_not_lose_the_machine(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """One that, unlike a full filesystem, ends the worker."""
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        replace, batch_rows = os.replace, sf.batch_rows

        def broken(src: Any, dst: Any) -> None:
            if threading.current_thread().name == "ltvmf1":
                raise OSError(errno.EIO, "Input/output error")
            replace(src, dst)

        def rows(dest: Path) -> list[dict[str, Any]]:
            monkeypatch.setattr(os, "replace", broken)
            return batch_rows(dest)

        monkeypatch.setattr(sf, "batch_rows", rows)
        assert _run(farm) == sf.EXIT_OK
        assert guest.frozen == []
        assert [n for n, _ in guest.captures] == ["ltvmf1"]
        assert ops.did("destroy", "ltvmf1") == 0
        on_disk = json.loads((farm.fdir / sf.STATE).read_text())
        w = on_disk["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        assert "could not be written" in w["frozen"]["errors"]["pause"]
        assert "Input/output error" in capsys.readouterr().out

    def test_a_bare_number_takes_every_form_of_its_names(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        """sanity has 27a, 27aa and 27Ca."""
        guest.listed = ["26", "27a", "27Ca", "28"]
        guest.scripts = {
            "ltvmf1": [
                {"rows": [("27a", "PASS", 3), ("27Ca", "PASS", 3)]},
                {"rows": [("27a", "PASS", 3), ("27Ca", "FAIL", 3)], "rc": 111},
            ]
        }
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        farm.cfg["subtests"] = ["27"]
        assert _run(farm) == sf.EXIT_OK
        assert {s["stop_on_error"] for s in guest.starts} == {
            sf.stop_list(["27"], ["27Ca"])
        }
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        assert [f["subtest"] for f in w["frozen"]["failed"]] == ["27Ca"]
        t = Tally.from_dict(w["tally"])
        assert (t.iterations, t.failures, t.infra) == (4, 1, 0)

    @pytest.mark.parametrize("listed", [["27a", "27Ca", "28"], None])
    def test_an_iteration_cap_counts_each_subtest_of_a_group(
        self, tmp_path: Path, guest: Guest, listed: list[str] | None
    ) -> None:
        """One whose names are not known asks for too many at first."""

        def batch(n: int) -> dict[str, Any]:
            names = ["27a"] * n + ["27Ca"] * n
            return {"rows": [(name, "PASS", 3) for name in names]}

        guest.listed = listed
        guest.scripts = {"ltvmf1": [batch(4), batch(2)]}
        farm, ops = _farm(
            *(tmp_path, guest, "--workers", "1", "--batch", "4"),
            *("--failures", "0", "--iterations", "12"),
        )
        farm.cfg["subtests"] = ["27"]
        assert _run(farm) == sf.EXIT_OK
        assert [s["repeat"] for s in guest.starts] == [4, 2]
        assert farm.state["stop_reason"] == "iterations"

    def test_a_cap_below_one_batch(self, tmp_path: Path, guest: Guest) -> None:
        guest.listed = ["27a", "27Ca"]
        guest.scripts = {
            "ltvmf1": [{"rows": [("27a", "PASS", 3), ("27Ca", "PASS", 3)]}]
        }
        farm, ops = _farm(
            *(tmp_path, guest, "--workers", "1"),
            *("--failures", "0", "--iterations", "2"),
        )
        farm.cfg["subtests"] = ["27"]
        assert _run(farm) == sf.EXIT_OK
        assert [s["repeat"] for s in guest.starts] == [1]

    def test_the_stop_list_is_of_the_suite_on_the_machine(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A list that cannot be read is guessed for that batch alone, and
        a machine made again can have another suite."""
        lists: list[Any] = [
            OSError(errno.ENOSPC, "No space left on device"),
            None,
            ["27Ca"],
            ["27Cb"],
        ]

        def listing(t: SuiteTarget, suite: str) -> list[str] | None:
            got = lists.pop(0)
            if isinstance(got, Exception):
                raise got
            return cast("list[str] | None", got)

        monkeypatch.setattr(suite_run, "deployed_subtests", listing)
        ok = {"rows": [("27a", "PASS", 3)]}
        fail = {"rows": [("27Cb", "FAIL", 3)], "rc": sf.STOP_NOW_RC}
        guest.scripts = {"ltvmf1": [ok, ok, ok, {"lost": True}, fail]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        farm.cfg["subtests"] = ["27"]
        assert _run(farm) == sf.EXIT_OK
        _no_worker_error(farm)
        assert ops.did("create", "ltvmf1") == 2
        assert [s["stop_on_error"] for s in guest.starts] == [
            sf.stop_list(["27"], listed)
            for listed in ([], [], ["27Ca"], ["27Ca"], ["27Cb"])
        ]
        out = capsys.readouterr().out
        assert out.count("could not list sanity's subtests") == 2
        assert "No space left on device" in out

    def test_no_pause_and_no_dump(self, tmp_path: Path, guest: Guest) -> None:
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1", "--no-pause")
        assert _run(farm) == sf.EXIT_OK
        assert farm.state["workers"]["ltvmf1"]["state"] == sf.FROZEN
        assert guest.frozen == [] and guest.dumps == []
        assert [n for n, _ in guest.captures] == ["ltvmf1"]
        s = sf.summarize(farm.fdir, farm.state)
        assert s["frozen"][0]["paused"] is False
        assert s["frozen"][0]["dumps"] == {}

    def test_a_crash_is_a_reproduction(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {
            "ltvmf1": [{"rows": [("56x", "PASS", 3)], "rebooted": ["ltvmf1"]}]
        }
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        _run(farm)
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        assert w["frozen"]["kind"] == "crash"
        t = Tally.from_dict(w["tally"])
        assert (t.crashes, t.failures, t.reproductions) == (1, 0, 1)
        assert farm.state["stop_reason"] == "failures"
        assert ops.did("destroy", "ltvmf1") == 0

    def test_qemu_gone_is_infra_and_remade(
        self,
        tmp_path: Path,
        guest: Guest,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        guest.scripts = {
            "ltvmf1": [
                {"lost": True, "rows": [("56x", "FAIL", 3)]},
                {"pass": True},
            ]
        }
        farm, ops = _farm(
            tmp_path,
            guest,
            "--workers",
            "1",
            "--batch",
            "3",
            "--iterations",
            "3",
        )
        assert _run(farm) == sf.EXIT_OK
        _no_worker_error(farm)
        w = farm.state["workers"]["ltvmf1"]
        t = Tally.from_dict(w["tally"])
        assert (t.iterations, t.reproductions, t.infra) == (3, 0, 1)
        assert w["state"] == sf.DONE
        assert ops.did("create", "ltvmf1") == 2
        # Destroyed after the loss, and again at the end.
        assert ops.did("destroy", "ltvmf1") == 2
        assert ops.did("collect", "ltvmf1") == 1
        assert farm.state["stop_reason"] == "iterations"
        [ev] = farm.state["events"]
        assert ev["kind"] == "infra"
        assert ev["reason"] == "QEMU gone on ltvmf1"
        assert guest.captures == [] and guest.frozen == []

        s = sf.summarize(farm.fdir, farm.state)
        assert s["total"]["infra"] == 1
        assert s["total"]["reproductions"] == 0
        assert [e["reason"] for e in s["infra_events"]] == [
            "QEMU gone on ltvmf1"
        ]
        out = capsys.readouterr().out
        assert "infrastructure trouble, not counted: 1 event(s)" in out
        assert "    ltvmf1: QEMU gone on ltvmf1" in out
        assert "FROZEN" not in out

    def test_a_cluster_node_gone_under_the_run_is_infra(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        # The run's own node answers and the run "goes on", waiting on
        # a server whose QEMU died: that is lost, not a slow batch.
        guest.nodes_per = 2
        guest.scripts = {"ltvmf1": [{"server_lost": True}, {"pass": True}]}
        argv = ["--workers", "1", "--batch", "2", "--iterations", "2"]
        farm, ops = _farm(tmp_path, guest, *argv)
        assert _run(farm) == sf.EXIT_OK
        _no_worker_error(farm)
        t = Tally.from_dict(farm.state["workers"]["ltvmf1"]["tally"])
        assert (t.iterations, t.reproductions, t.infra) == (2, 0, 1)
        assert farm.state["events"][0]["reason"] == "QEMU gone on ltvmf1-n1"
        assert ops.did("create", "ltvmf1") == 2

    def test_ssh_lost_is_infra_and_remade(
        self, tmp_path: Path, guest: Guest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sf.suite_watch, "LOST_SECONDS", 0)
        guest.scripts = {"ltvmf1": [{"silent": True}, {"pass": True}]}
        argv = ["--workers", "1", "--batch", "2", "--iterations", "2"]
        farm, ops = _farm(tmp_path, guest, *argv)
        _run(farm)
        _no_worker_error(farm)
        w = farm.state["workers"]["ltvmf1"]
        t = Tally.from_dict(w["tally"])
        assert (t.iterations, t.infra) == (2, 1)
        assert farm.state["events"][0]["reason"] == ("lost: ltvmf1: no answer")
        assert ops.did("create", "ltvmf1") == 2

    def test_remakes_are_bounded(self, tmp_path: Path, guest: Guest) -> None:
        guest.scripts = {"ltvmf1": [{"lost": True}] * 5}
        farm, ops = _farm(
            tmp_path, guest, "--workers", "1", "--max-remakes", "1"
        )
        assert _run(farm) == sf.EXIT_ERROR
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.LOST
        assert ops.did("create", "ltvmf1") == 2
        assert Tally.from_dict(w["tally"]).infra == 2
        assert farm.state["stop_reason"] == "every worker ended"

    def test_an_adopted_machine_is_never_destroyed(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {
            "vmA": [{**FAIL_BATCH, "after": "vmB"}],
            "vmB": [{"hang": True}],
        }
        farm, ops = _farm(tmp_path, guest, names=["vmA", "vmB"], adopted=True)
        _run(farm)
        _no_worker_error(farm)
        assert ops.calls == [c for c in ops.calls if c[0] == "collect"], (
            "no create, deploy or destroy on an adopted machine"
        )
        a, b = farm.state["workers"]["vmA"], farm.state["workers"]["vmB"]
        assert a["state"] == sf.FROZEN
        assert b["state"] == sf.DONE
        assert not b.get("destroyed")
        assert any(n == "vmB" and "pkill" in c for n, c in guest.ssh)

    def test_a_lost_adopted_machine_is_not_remade(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {"vmA": [{"lost": True}]}
        farm, ops = _farm(tmp_path, guest, names=["vmA"], adopted=True)
        _run(farm)
        assert farm.state["workers"]["vmA"]["state"] == sf.LOST
        assert ops.calls == []

    def test_an_iteration_cap_stops_without_killing(
        self, tmp_path: Path, guest: Guest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        guest.scripts = {
            "ltvmf1": [{"pass": True}] * 5,
            "ltvmf2": [{"pass": True}] * 5,
        }
        farm, ops = _farm(tmp_path, guest, "--iterations", "4")
        # Else the first may reach the cap before the second is made.
        both = threading.Barrier(2, timeout=10)
        create = ops.create

        def create_both(name: str, shape: str = "single") -> bool:
            both.wait()
            return create(name, shape)

        monkeypatch.setattr(ops, "create", create_both)
        assert _run(farm) == sf.EXIT_OK
        _no_worker_error(farm)
        assert farm.state["stop_reason"] == "iterations"
        assert not any("pkill" in c for _, c in guest.ssh)
        total = farm.total()
        assert total.iterations >= 4
        assert total.reproductions == 0
        for name in ("ltvmf1", "ltvmf2"):
            w = farm.state["workers"][name]
            assert w["state"] == sf.DONE
            assert w["destroyed"] is True
            assert ops.did("destroy", name) == 1
        assert all(s["repeat"] <= 4 for s in guest.starts)

    def test_only_skips_stops_the_farm(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {"ltvmf1": [{"rows": [("56x", "SKIP", 0)]}]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        assert _run(farm) == sf.EXIT_ERROR
        assert farm.state["stop_reason"] == "skipped"
        assert [e["kind"] for e in farm.state["events"]] == ["skipped"]
        assert ops.did("destroy", "ltvmf1") == 1

    def test_repeated_infra_on_a_live_machine_ends(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {"ltvmf1": [{"start_error": True}] * 10_000}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        th = threading.Thread(target=farm.worker, args=("ltvmf1",))
        th.daemon = True
        th.start()
        th.join(30)
        ended = not th.is_alive()
        farm.request_stop("test over", kill=True)
        th.join(5)
        assert ended
        infra = Tally.from_dict(farm.state["workers"]["ltvmf1"]["tally"]).infra
        # Each of the 1 + max_remakes machines takes max_remakes + 1
        # failed batches before it is given up.
        assert infra <= (farm.cfg["max_remakes"] + 1) ** 2

    def test_a_failed_pause_is_not_reported_paused(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.freeze_result = "error: stop: no socket"
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        _run(farm)
        assert farm.state["workers"]["ltvmf1"]["state"] == sf.FROZEN
        s = sf.summarize(farm.fdir, farm.state)
        assert s["frozen"][0]["paused"] is False

    def test_a_stop_sent_after_the_run_failed_keeps_its_fail(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        # ltvmf2's auster stopped at a failure of its own (rc 111) just
        # as the farm sent its stop: a reproduction, not a stopped run.
        guest.scripts = {
            "ltvmf1": [{**FAIL_BATCH, "after": "ltvmf2"}],
            "ltvmf2": [{**FAIL_BATCH, "ends_on_kill": True}],
        }
        farm, ops = _farm(tmp_path, guest)
        _run(farm)
        _no_worker_error(farm)
        w2 = farm.state["workers"]["ltvmf2"]
        assert w2["state"] == sf.FROZEN
        assert w2["frozen"]["kind"] == "failure"
        t2 = Tally.from_dict(w2["tally"])
        assert (t2.iterations, t2.failures) == (2, 1)
        assert ops.did("destroy", "ltvmf2") == 0
        assert [n for n, c in guest.ssh if "pkill" in c] == ["ltvmf2"]

    def test_a_failed_stop_is_sent_again(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.kill_fail = 1
        guest.scripts = {
            "ltvmf1": [{**FAIL_BATCH, "after": "ltvmf2"}],
            "ltvmf2": [{"hang": True}],
        }
        farm, ops = _farm(tmp_path, guest)
        _run(farm)
        _no_worker_error(farm)
        kills = [n for n, c in guest.ssh if "pkill" in c]
        assert kills == ["ltvmf2", "ltvmf2"]
        w2 = farm.state["workers"]["ltvmf2"]
        assert w2["state"] == sf.DONE
        assert w2["destroyed"] is True

    NO_ROWS_111 = {
        "rows": [],
        "rc": sf.STOP_NOW_RC,
        "current": "== sanity test 56x: a racy one ==",
    }

    def test_rc_111_with_no_rows_is_a_failure(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        # The copy of the run came back empty; auster's rc says a
        # subtest failed.  The cap ends the farm whatever is counted.
        guest.scripts = {
            "ltvmf1": [self.NO_ROWS_111],
            "ltvmf2": [{"pass": True}],
        }
        argv = ["--workers", "1", "--batch", "1", "--iterations", "1"]
        farm, ops = _farm(tmp_path, guest, *argv)
        _run(farm)
        _no_worker_error(farm)
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        [f] = w["frozen"]["failed"]
        assert (f["subtest"], f["status"]) == ("56x", "FAIL")
        assert "rc 111" in f["error"]
        assert [e["kind"] for e in farm.state["events"]] == ["failure"]

    def test_rc_111_with_no_rows_counts_as_a_reproduction(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {
            "ltvmf1": [self.NO_ROWS_111],
            "ltvmf2": [{"pass": True}],
        }
        argv = ["--workers", "1", "--batch", "1", "--iterations", "1"]
        farm, ops = _farm(tmp_path, guest, *argv)
        _run(farm)
        t = Tally.from_dict(farm.state["workers"]["ltvmf1"]["tally"])
        assert (t.iterations, t.failures) == (1, 1)
        assert farm.state["stop_reason"] == "failures"

    def test_a_hang_is_frozen_as_one_iteration(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {
            "ltvmf1": [{"hang": True, "current": "== sanity test 56x: slow =="}]
        }
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        farm.cfg["hang_minutes"] = 0.1 / 60
        _run(farm)
        _no_worker_error(farm)
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        assert w["frozen"]["kind"] == "hang"
        assert w["frozen"]["failed"][0]["status"] == "HANG"
        assert w["frozen"]["failed"][0]["subtest"] == "56x"
        t = Tally.from_dict(w["tally"])
        assert (t.iterations, t.failures) == (1, 1)
        assert t.by_subtest == {"56x": {"iterations": 1, "failures": 1}}
        assert farm.state["stop_reason"] == "failures"
        # The hung run is left as it is, for the evidence.
        assert not any("pkill" in c for _, c in guest.ssh)

    @pytest.mark.parametrize(
        "suite,only,current,log,want",
        [
            ("sanity", "56x", "== sanity test 56x: two ==", "", "56x"),
            ("sanity", "56", "== sanity test 56x: two ==", "", "56x"),
            ("sanity", "56x", "", "", None),
            # Not the farm's: the suite's own steps, one that SANITY_ONLY
            # adds, and the subtests of a suite that one of them runs.
            ("sanity", "56x", "== sanity test cleanup: c ==", "", None),
            ("sanity", "56x", "== sanity test 1: one ==", "", None),
            (
                "sanity-compr",
                "sanity",
                "== sanity test 27a: inner ==",
                "== sanity-compr test sanity: all of it == 1 (1798690705)\n"
                "== sanity test 27a: inner == 1 (1798690706)\n",
                "sanity",
            ),
            ("sanity-compr", "27a", "== sanity test 27a: inner ==", "", None),
            # What came back of the run goes further than the last look.
            (
                "sanity",
                "56w 56x",
                "== sanity test 56w: one ==",
                "== sanity test 56w: one == 1 (1798690705)\n"
                "== sanity test 56x: two == 1 (1798690709)\n",
                "56x",
            ),
        ],
    )
    def test_what_a_batch_was_last_in(
        self,
        tmp_path: Path,
        guest: Guest,
        suite: str,
        only: str,
        current: str,
        log: str,
        want: str | None,
    ) -> None:
        farm, _ = _farm(tmp_path, guest)
        farm.cfg["subtests"] = only.split()
        dest = tmp_path / "batch"
        dest.mkdir()
        (dest / f"{suite}.suite_log.ltvmf1.log").write_text(log)
        job = Job(id=RID, suite=suite, only=only.split())
        at = 1798690705 if current else None
        st = RunStatus(RID, "running", current=current, test_started=at)
        assert farm.last_subtest(job, dest, st) == want

    def test_hang_minutes_0_is_off(self, tmp_path: Path, guest: Guest) -> None:
        guest.scripts = {"ltvmf1": [{"hang": True}]}
        farm, ops = _farm(
            tmp_path, guest, "--workers", "1", "--hang-minutes", "0"
        )
        th = threading.Thread(target=farm.worker, args=("ltvmf1",))
        th.daemon = True
        th.start()
        assert guest._event("ltvmf1").wait(30)
        time.sleep(0.2)
        assert th.is_alive()
        assert farm.worker_rec("ltvmf1")["state"] == sf.RUNNING
        farm.request_stop("test over", kill=True)
        th.join(5)
        assert farm.worker_rec("ltvmf1")["state"] == sf.DONE

    def test_a_server_gone_keeps_the_passes(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.nodes_per = 2
        rows = [("56x", "PASS", 3), ("56x", "PASS", 3), ("56x", "FAIL", 3)]
        guest.scripts = {
            "ltvmf1": [{"server_lost": True, "rows": rows}, {"pass": True}]
        }
        argv = ["--workers", "1", "--batch", "2", "--iterations", "3"]
        farm, ops = _farm(tmp_path, guest, *argv)
        _run(farm)
        _no_worker_error(farm)
        t = Tally.from_dict(farm.state["workers"]["ltvmf1"]["tally"])
        assert (t.failures, t.infra) == (0, 1)
        # The two passes before the server went, then the new machine's.
        assert t.iterations == 3
        assert ops.did("collect", "ltvmf1") == 2

    def test_a_freeze_brings_in_a_new_machine(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {"ltvmf1": [FAIL_BATCH], "ltvmf2": [FAIL_BATCH]}
        argv = ["--workers", "1", "--failures", "2"]
        farm, ops = _farm(tmp_path, guest, *argv)
        assert _run(farm) == sf.EXIT_OK
        _no_worker_error(farm)
        ws = farm.state["workers"]
        assert sorted(ws) == ["ltvmf1", "ltvmf2"]
        assert ws["ltvmf1"]["state"] == ws["ltvmf2"]["state"] == sf.FROZEN
        assert ops.did("create", "ltvmf2") == 1
        assert ops.did("destroy", "ltvmf1") == 0
        assert ops.did("destroy", "ltvmf2") == 0
        assert farm.total().failures == 2
        assert farm.state["stop_reason"] == "failures"

    def test_no_new_machine_once_the_rule_is_met(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        guest.farm = None
        th = threading.Thread(target=farm.worker, args=("ltvmf1",))
        th.daemon = True
        th.start()
        th.join(5)
        new = sorted(farm.state["workers"])
        farm.request_stop("test over", kill=True)
        for t in list(farm.threads):
            t.join(5)
        assert new == ["ltvmf1"]

    def test_a_machine_not_ours_after_create_is_left(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        ops.taken = {"ltvmf1"}
        assert _run(farm) == sf.EXIT_ERROR
        w = farm.state["workers"]["ltvmf1"]
        assert w["not_ours"] is True
        assert w["state"] == sf.LOST
        assert ops.did("create", "ltvmf1") == 1
        assert ops.did("destroy", "ltvmf1") == 0
        assert ops.did("deploy", "ltvmf1") == 0
        [ev] = farm.state["events"]
        assert "not this farm's" in ev["reason"]

    def test_a_capture_error_keeps_the_machine(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.capture_error = RuntimeError("ssh died")
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        _run(farm)
        _no_worker_error(farm)
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN and w["keep"] is True
        assert "capture ltvmf1" in w["frozen"]["errors"]
        assert guest.frozen == [["ltvmf1"]]
        assert ops.did("destroy", "ltvmf1") == 0

    def test_an_escaping_error_still_keeps_the_machine(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.collect_error = ValueError("bad rsync output")
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        _run(farm)
        w = farm.state["workers"]["ltvmf1"]
        assert w["state"] == sf.FROZEN
        assert ops.did("destroy", "ltvmf1") == 0

    def test_a_copy_error_does_not_skip_the_pause(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        guest.collect_error = ValueError("bad rsync output")
        guest.scripts = {"ltvmf1": [FAIL_BATCH]}
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        _run(farm)
        assert guest.frozen == [["ltvmf1"]]


# -- summaries -------------------------------------------------------------------


def _state(tmp_path: Path, workers: dict[str, dict[str, Any]]) -> dict:
    cfg = _cfg(tmp_path)
    full = {}
    for name, w in workers.items():
        full[name] = {
            "adopted": False,
            "tally": Tally().to_dict(),
            "batches": 1,
            **w,
        }
    return {
        "version": 1,
        "config": cfg,
        "started": 1000.0,
        "ended": 1600.0,
        "stop_reason": "failures",
        "workers": full,
        "events": [
            {"t": 1100.0, "machine": "own2", "kind": "infra", "reason": "x"},
            {"t": 1200.0, "machine": "own1", "kind": "failure"},
        ],
    }


def _frozen(nodes: list[str], paused: bool = True) -> dict[str, Any]:
    return {
        "kind": "failure",
        "run_id": RID,
        "failed": [{"subtest": "test_56x", "status": "FAIL", "error": "e"}],
        "nodes": nodes,
        "dir": "/farm/frozen/x",
        "paused": {n: "paused" for n in nodes} if paused else {},
        "dumps": {
            nodes[0]: {"path": "/v0", "bytes": 4096, "errors": {}},
            nodes[-1]: {"path": "/v1", "errors": {"dump": "no room"}},
        },
    }


class TestSummary:
    def test_summarize_and_print(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        t = Tally()
        for _ in range(9):
            t.add_iteration("test_56x", "PASS", 2.0)
        t.add_iteration("test_56x", "FAIL", 2.0)
        bad = Tally()
        bad.add_infra()
        st = _state(
            tmp_path,
            {
                "own1": {
                    "state": sf.FROZEN,
                    "tally": t.to_dict(),
                    "frozen": _frozen(["own1-n1", "own1-n2"]),
                },
                "own2": {"state": sf.DONE, "tally": bad.to_dict()},
                "on1": {
                    "state": sf.RUNNING,
                    "adopted": True,
                    "live": [4, 0],
                },
            },
        )
        s = sf.summarize(tmp_path, st)
        assert s["state"] == "ended"
        assert s["elapsed_seconds"] == 600.0
        assert s["total"]["iterations"] == 10
        assert s["total"]["reproductions"] == 1
        assert s["total"]["infra"] == 1
        assert [e["machine"] for e in s["infra_events"]] == ["own2"]
        [f] = s["frozen"]
        assert f["dumps"] == {"own1-n1": "/v0"}
        rows = {w["machine"]: w for w in s["workers"]}
        assert rows["on1"]["adopted"] is True
        assert rows["own2"]["infra"] == 1

        sf.print_summary(s)
        out = capsys.readouterr().out
        assert "10 iterations, 1 reproduction" in out
        assert "infrastructure trouble, not counted: 1 event(s)" in out
        assert "    own2: x" in out
        assert "on1: running, 0 iterations" in out and "batch at 4" in out
        assert "FROZEN own1 (test_56x FAIL): evidence in /farm/frozen/x" in out
        assert f"--thaw {tmp_path}, then ssh own1-n1" in out
        assert "vmcore of own1-n1: /v0" in out
        assert "vmcore of own1-n2" not in out
        assert f"release: ltvm suite flake --release {tmp_path}" in out

    @pytest.mark.parametrize(
        ("ran", "interval"), [(["27a"], "geometric"), (["27a", "27Ca"], None)]
    )
    def test_a_group_has_the_interval_of_one_subtest_when_one_ran(
        self, tmp_path: Path, ran: list[str], interval: str | None
    ) -> None:
        """So has a farm that an earlier ltvm left."""
        t = Tally()
        for name in ran:
            t.add_iteration(name, "PASS", 2.0)
        t.add_iteration(ran[-1], "FAIL", 2.0)
        st = _state(
            tmp_path, {"own1": {"state": sf.FROZEN, "tally": t.to_dict()}}
        )
        st["config"]["subtests"] = ["27"]
        assert sf.summarize(tmp_path, st)["total"]["interval"] == interval

    def test_a_running_frozen_machine_says_ssh(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        st = _state(
            tmp_path,
            {
                "own1": {
                    "state": sf.FROZEN,
                    "frozen": _frozen(["a", "b"], False),
                }
            },
        )
        sf.print_summary(sf.summarize(tmp_path, st))
        out = capsys.readouterr().out
        assert "running; ssh a  (nodes: a b)" in out
        assert "--thaw" not in out

    def test_status_reads_the_state(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        st = _state(tmp_path, {"own1": {"state": sf.DONE}})
        del st["ended"]
        (tmp_path / sf.STATE).write_text(json.dumps(st))
        assert sf.cmd_status(str(tmp_path), True) == sf.EXIT_OK
        s = json.loads(capsys.readouterr().out)
        assert s["runner_alive"] is False
        assert s["state"] == "runner gone"

    def test_a_held_lock_is_a_live_runner(self, tmp_path: Path) -> None:
        st = _state(tmp_path, {"own1": {"state": sf.DONE}})
        assert sf.runner_alive(st, tmp_path) is False
        held = queue_base.try_runner_lock(tmp_path)
        assert held is not None
        try:
            assert queue_base.try_runner_lock(tmp_path) is None
            assert sf.runner_alive(st, tmp_path) is True
        finally:
            held.close()
        assert sf.runner_alive(st, tmp_path) is False

    def test_destroy_failed_and_the_stop_note(self, tmp_path: Path) -> None:
        t = Tally()
        t.add_iteration("56x", "FAIL", 1.0)
        st = _state(
            tmp_path,
            {
                "own1": {"state": sf.DONE, "destroy_failed": True},
                "own2": {
                    "state": sf.DONE,
                    "destroy_failed": True,
                    "destroyed": True,
                },
                "own3": {"state": sf.DONE, "tally": t.to_dict()},
            },
        )
        s = sf.summarize(tmp_path, st)
        rows = {w["machine"]: w["destroy_failed"] for w in s["workers"]}
        assert rows == {"own1": True, "own2": False, "own3": False}
        assert "stopped at the first failure" in s["total"]["note"]
        assert s["total"]["interval"] == "geometric"
        assert "runs_for_95" not in s["total"]
        st["stop_reason"] = "iterations"
        assert "note" not in sf.summarize(tmp_path, st)["total"]


# -- release and thaw ------------------------------------------------------------


class TestReleaseAndThaw:
    def _write(self, tmp_path: Path) -> tuple[Path, dict[str, Any]]:
        st = _state(
            tmp_path,
            {
                "own1": {"state": sf.FROZEN, "frozen": _frozen(["own1"])},
                "on1": {
                    "state": sf.FROZEN,
                    "adopted": True,
                    "frozen": _frozen(["on1-a", "on1-b"]),
                },
                "own2": {"state": sf.DONE},
                "own3": {"state": sf.DONE},
                "rel": {"state": sf.RELEASED},
            },
        )
        fdir = tmp_path / "farm"
        fdir.mkdir()
        (fdir / sf.STATE).write_text(json.dumps(st))
        return fdir, st

    def test_release(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fdir, st = self._write(tmp_path)
        ops = FakeOps(st["config"], fdir, guest)
        ops.vms = {"own1"}
        ops.foreign = {"own3"}
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        assert sf.cmd_release(str(fdir), True) == sf.EXIT_OK
        out = json.loads(capsys.readouterr().out)
        assert out == {
            "own1": "destroyed",
            "on1": "thawed (not this farm's to destroy)",
            "own2": "gone",
            "own3": "not this farm's, left alone",
        }
        assert [c for c in ops.calls if c[0] == "destroy"] == [
            ("destroy", "own1")
        ]
        assert guest.thawed == [["on1-a", "on1-b"]]
        after = json.loads((fdir / sf.STATE).read_text())["workers"]
        assert {n: w["state"] for n, w in after.items()} == {
            "own1": sf.RELEASED,
            "on1": sf.RELEASED,
            "own2": sf.RELEASED,
            "own3": sf.DONE,
            "rel": sf.RELEASED,
        }

    @pytest.mark.parametrize("command", [sf.cmd_release, sf.cmd_thaw])
    def test_a_full_filesystem(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        no_room: set[str],
        capsys: pytest.CaptureFixture[str],
        command: Callable[[str, bool], int],
    ) -> None:
        """What was done is told, and that it was not recorded."""
        fdir, st = self._write(tmp_path)
        ops = FakeOps(st["config"], fdir, guest)
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        no_room.add(sf.STATE)
        assert command(str(fdir), False) == sf.EXIT_ERROR
        assert ["on1-a", "on1-b"] in guest.thawed
        out = capsys.readouterr().out
        assert f"cannot write {fdir / sf.STATE}" in out and "on1: " in out

    def test_no_room_for_the_summary(
        self,
        tmp_path: Path,
        guest: Guest,
        no_room: set[str],
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fdir, _ = self._write(tmp_path)
        no_room.add(sf.SUMMARY)
        assert sf.cmd_collect(str(fdir), False) == sf.EXIT_ERROR
        out = capsys.readouterr().out
        assert f"cannot write {fdir / sf.SUMMARY}" in out
        assert f"flake farm {fdir}" in out and "summary: " not in out

    def test_release_refuses_a_running_farm(
        self, tmp_path: Path, guest: Guest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fdir, st = self._write(tmp_path)
        st["runner"] = {"pid": os.getpid(), "host": os.uname()[1]}
        del st["ended"]
        (fdir / sf.STATE).write_text(json.dumps(st))
        ops = FakeOps(st["config"], fdir, guest)
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        with pytest.raises(SystemExit):
            sf.cmd_release(str(fdir), False)
        assert ops.calls == [] and guest.thawed == []

    def test_thaw(
        self,
        tmp_path: Path,
        guest: Guest,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fdir, _ = self._write(tmp_path)
        assert sf.cmd_thaw(str(fdir), False) == sf.EXIT_OK
        assert guest.thawed == [["own1"], ["on1-a", "on1-b"]]
        out = capsys.readouterr().out
        assert "own1: own1 running" in out
        assert "on1: on1-a running, on1-b running" in out
        after = json.loads((fdir / sf.STATE).read_text())["workers"]
        assert after["own1"]["frozen"]["paused"] == {}
        assert after["own1"]["state"] == sf.FROZEN
        s = sf.summarize(fdir, json.loads((fdir / sf.STATE).read_text()))
        assert all(not f["paused"] for f in s["frozen"])

    def test_release_reports_a_failed_destroy(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fdir, st = self._write(tmp_path)
        ops = FakeOps(st["config"], fdir, guest)
        ops.vms = {"own1"}
        ops.fail_destroy = {"own1"}
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        assert sf.cmd_release(str(fdir), False) == sf.EXIT_ERROR
        assert "own1: destroy failed" in capsys.readouterr().out
        after = json.loads((fdir / sf.STATE).read_text())["workers"]
        assert after["own1"]["state"] == sf.FROZEN

    def _host_dump(self, vm: str) -> Path:
        d = host_dump.new_dump_dir(vm)
        (d / host_dump.VMCORE).write_text("host core")
        return d

    def test_release_saves_a_host_dump_the_capture_did_not(
        self, tmp_path: Path, guest: Guest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fdir, st = self._write(tmp_path)
        d = self._host_dump("own1")
        ops = FakeOps(st["config"], fdir, guest)
        ops.vms = {"own1"}
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        assert sf.cmd_release(str(fdir), False) == sf.EXIT_OK
        assert ops.did("destroy", "own1") == 1
        saved = fdir / "frozen" / "own1" / "own1" / "crash" / d.name
        assert (saved / host_dump.VMCORE).read_text() == "host core"

    def test_release_keeps_a_vm_whose_dump_cannot_be_saved(
        self,
        tmp_path: Path,
        guest: Guest,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fdir, st = self._write(tmp_path)
        self._host_dump("own1")
        ops = FakeOps(st["config"], fdir, guest)
        ops.vms = {"own1"}
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)

        def full(src: Path, dest: Path) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(host_dump, "copy_dump", full)
        assert sf.cmd_release(str(fdir), False) == sf.EXIT_ERROR
        assert ops.did("destroy", "own1") == 0
        out = capsys.readouterr().out
        assert "own1: crash dump not saved" in out
        assert "No space left" in out
        after = json.loads((fdir / sf.STATE).read_text())["workers"]
        assert after["own1"]["state"] == sf.FROZEN

    def test_release_keeps_a_vm_whose_dumps_cannot_be_listed(
        self, tmp_path: Path, guest: Guest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fdir, st = self._write(tmp_path)
        locked = self._host_dump("own1").parent
        ops = FakeOps(st["config"], fdir, guest)
        ops.vms = {"own1"}
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        locked.chmod(0)
        try:
            if os.access(locked, os.R_OK):
                pytest.skip("root reads any directory")
            assert sf.cmd_release(str(fdir), False) == sf.EXIT_ERROR
        finally:
            locked.chmod(0o755)
        assert ops.did("destroy", "own1") == 0

    def test_the_capture_takes_dumps_since_the_farm_began(
        self, tmp_path: Path, guest: Guest, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        farm, _ = _farm(tmp_path, guest, names=["w1"])
        seen: list[float] = []

        def capture(node: str, dest: Path, since: float = 0) -> dict[str, Any]:
            seen.append(since)
            return {"files": {}, "errors": {}}

        monkeypatch.setattr(sf.suite_capture, "capture_node", capture)
        farm.freeze("w1", {"kind": "failure"})
        assert seen and set(seen) == {farm.state["started"]}

    def test_a_lost_machines_dump_is_saved_before_it_is_destroyed(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        farm, ops = _farm(tmp_path, guest, names=["w1"])
        ops.vms = {"w1"}
        d = self._host_dump("w1")
        assert farm.destroy("w1")
        assert ops.did("destroy", "w1") == 1
        saved = farm.fdir / "workers" / "w1" / "w1" / "crash" / d.name
        assert (saved / host_dump.VMCORE).read_text() == "host core"

    def test_thaw_leaves_a_vm_that_is_not_the_frozen_one(
        self,
        tmp_path: Path,
        guest: Guest,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        fdir, st = self._write(tmp_path)
        st["workers"]["own1"]["frozen"]["qemu"] = {"own1": 100}
        st["workers"]["on1"]["frozen"]["qemu"] = {"on1-a": 7, "on1-b": 8}
        guest.pids = {"own1": 200, "on1-a": 7, "on1-b": 8}
        (fdir / sf.STATE).write_text(json.dumps(st))
        assert sf.cmd_thaw(str(fdir), True) == sf.EXIT_ERROR
        out = json.loads(capsys.readouterr().out)
        assert out["own1"]["own1"].startswith("error: not the VM")
        assert guest.thawed == [["on1-a", "on1-b"]]
        after = json.loads((fdir / sf.STATE).read_text())["workers"]
        assert after["own1"]["frozen"]["paused"] == {"own1": "paused"}
        assert after["on1"]["frozen"]["paused"] == {}

    def test_thaw_asks_a_live_runner(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        fdir, _ = self._write(tmp_path)
        held = queue_base.try_runner_lock(fdir)
        try:
            assert sf.cmd_thaw(str(fdir), False) == sf.EXIT_OK
        finally:
            held.close()
        assert json.loads((fdir / sf.CONTROL).read_text()) == {"thaw": True}
        assert guest.thawed == []

    def test_the_runner_thaws_on_request(
        self, tmp_path: Path, guest: Guest
    ) -> None:
        farm, ops = _farm(tmp_path, guest, "--workers", "1")
        farm.state["workers"]["ltvmf1"].update(
            state=sf.FROZEN, frozen=_frozen(["ltvmf1"])
        )
        (farm.fdir / sf.CONTROL).write_text(json.dumps({"thaw": True}))
        farm.check()
        assert guest.thawed == [["ltvmf1"]]
        assert not (farm.fdir / sf.CONTROL).exists()
        assert farm.state["workers"]["ltvmf1"]["frozen"]["paused"] == {}
        assert farm.stopping is None
