"""ltvm suite --wait-census and `ltvm suite waits`: the guest script, the
run.sh and setup it adds, collecting it, and the report over a run
built here.  ssh and rsync are mocked; the guest script runs here
against a scratch directory."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import suite_run, wait_census, wait_report
from tests.host_marks import needs_proc

RID = "sanity-20261213-120000"


def _bash5() -> bool:
    bash = shutil.which("bash")
    if not bash:
        return False
    r = subprocess.run(
        [bash, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
    )
    return r.stdout.strip().isdigit() and int(r.stdout) >= 5


needs_bash5 = pytest.mark.skipif(not _bash5(), reason="needs bash 5")


# -- the guest script -------------------------------------------------


@needs_bash5
class TestCensusScript:
    def test_logs_each_sleep_with_its_stack(self, tmp_path: Path) -> None:
        d = tmp_path / "w"
        d.mkdir()
        script = tmp_path / "t.sh"
        script.write_text(
            f". {wait_census.SCRIPT}\n"
            "helper() { sleep 0.01; }\n"
            "test_1() { helper; }\n"
            "export TESTSUITE=sanity TESTNAME=test_1\n"
            "test_1\n"
            "bash -c 'sleep 0.01 0.01'\n"
            "set -x\n"
            "sleep 0.01\n"
        )
        env = dict(os.environ, LTVM_WAITS_DIR=str(d))
        r = subprocess.run(
            ["bash", str(script)], env=env, capture_output=True, text=True
        )
        assert r.returncode == 0
        # xtrace off inside the function: no trace of its body.
        assert "_ltvm_t0" not in r.stderr
        lines = (d / "sleeps.log").read_text().splitlines()
        assert len(lines) == 3
        f = lines[0].split("\t")
        assert float(f[1]) - float(f[0]) >= 0.009
        assert f[2:7:1][:4] == ["0", "0.01", "sanity", "test_1"]
        assert f[7] == "helper@t.sh:2<test_1@t.sh:3<main@t.sh:5"
        # A child bash inherits the function; its stack ends there.
        g = lines[1].split("\t")
        assert g[3] == "0.01 0.01" and g[7] == ""
        assert g[8] == "sleep 0.01 0.01"
        assert lines[2].split("\t")[7] == "main@t.sh:8"

    def test_keeps_the_status_and_hides_a_failed_log(
        self, tmp_path: Path
    ) -> None:
        env = dict(os.environ, LTVM_WAITS_DIR=str(tmp_path / "missing"))
        r = subprocess.run(
            [
                "bash",
                "-c",
                f". {wait_census.SCRIPT}; sleep bogus; echo rc=$?",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert r.stdout.strip() == "rc=1"
        assert "missing" not in r.stderr

    def test_without_a_run_defines_nothing(self, tmp_path: Path) -> None:
        env = {k: v for k, v in os.environ.items() if k != "LTVM_WAITS_DIR"}
        r = subprocess.run(
            ["bash", "-c", f". {wait_census.SCRIPT}; type -t sleep"],
            env=env,
            capture_output=True,
            text=True,
        )
        if Path("/var/tmp/ltvm-waits/active").exists():
            pytest.skip("a census run is active on this host")
        assert r.stdout.strip() == "file"

    @needs_proc
    def test_sampler_writes_cpu_lines_until_stopped(
        self, tmp_path: Path
    ) -> None:
        p = subprocess.Popen(
            ["bash", str(wait_census.SCRIPT), "sample", str(tmp_path)]
        )
        time.sleep(1.5)
        (tmp_path / "stop").touch()
        p.wait(timeout=10)
        lines = (tmp_path / "cpu.log").read_text().splitlines()
        assert lines[0].startswith("# ncpu ")
        assert len(lines) >= 2 and len(lines[1].split()) == 9


# -- run.sh and setup -------------------------------------------------


class TestRunScript:
    def test_off_by_default(self) -> None:
        s = suite_run.run_script(RID, "/usr/lib64/lustre", "sanity")
        assert wait_census.MARK not in s

    def test_sources_before_auster_and_stops_before_done(self) -> None:
        s = suite_run.run_script(
            RID, "/usr/lib64/lustre", "sanity", census=True
        )
        lines = s.splitlines()
        src = lines.index(f". {wait_census.ROOT}/census.sh")
        auster = next(i for i, x in enumerate(lines) if "auster -k" in x)
        cleanup = next(i for i, x in enumerate(lines) if "llmountcleanup" in x)
        assert cleanup < src < auster
        assert f"export LTVM_WAITS_DIR={wait_census.ROOT}/{RID}" in lines
        assert lines[auster + 1] == "rc=$?"
        assert lines[-2] == f": > {wait_census.ROOT}/{RID}/stop"
        assert lines[-1] == f"echo rc=$rc > /root/ltvm-suite/{RID}/done"

    def test_with_a_kept_mount_and_random_order(self) -> None:
        s = suite_run.run_script(
            RID,
            "/usr/lib64/lustre",
            "sanity",
            keep_mounted=True,
            reuse=True,
            random_seed=7,
            census=True,
        )
        lines = s.splitlines()
        src = lines.index(f". {wait_census.ROOT}/census.sh")
        auster = next(
            i
            for i, x in enumerate(lines)
            if f"/root/ltvm-suite/{RID}/auster -k" in x
        )
        reuse = next(i for i, x in enumerate(lines) if "reused" in x)
        assert reuse < src < auster
        assert "LTVM_RANDOM_SEED=7" in lines[auster]
        assert lines[auster + 1] == "rc=$?"
        assert lines[-1] == f"echo rc=$rc > /root/ltvm-suite/{RID}/done"

    def test_not_with_timewarp(self) -> None:
        with pytest.raises(ValueError):
            suite_run.run_script(
                RID, "/usr/lib64/lustre", "sanity", timewarp=True, census=True
            )

    @needs_bash5
    @needs_proc
    def test_setup_installs_hooks_once_and_samples(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "waits"
        monkeypatch.setattr(wait_census, "ROOT", str(root))
        lib = tmp_path / "lustre"
        (lib / "tests" / "cfg").mkdir(parents=True)
        cfg = lib / "tests" / "cfg" / "local.sh"
        cfg.write_text("OSTCOUNT=2\n")
        cmd = wait_census.setup_command(RID, str(lib), "exec")
        text = wait_census.script_text()
        for _ in range(2):
            subprocess.run(
                ["bash", "-c", cmd], input=text, text=True, check=True
            )
        d = root / RID
        assert (root / "census.sh").read_text() == text
        assert (root / "active").read_text() == f"{RID}\n"
        assert (d / "role").read_text() == "exec\n"
        assert oct(d.stat().st_mode & 0o7777) == "0o1777"
        assert cfg.read_text().count(wait_census.HOOK) == 1
        subprocess.run(
            ["bash", "-c", wait_census.stop_command(RID)], check=True
        )
        assert (d / "stop").exists() and not (root / "active").exists()
        for _ in range(50):
            if (d / "cpu.log").exists():
                break
            time.sleep(0.1)
        assert (d / "cpu.log").read_text().startswith("# ncpu ")


class FakeGuest:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    def __call__(
        self,
        node: str,
        command: str,
        *,
        stdin: str | None = None,
        timeout: int = 60,
    ) -> subprocess.CompletedProcess:
        self.calls.append((node, command, stdin))
        return subprocess.CompletedProcess([], 0, "", "")


class TestStartAndCollect:
    @pytest.fixture
    def cluster(self, monkeypatch: pytest.MonkeyPatch) -> suite_run.SuiteTarget:
        monkeypatch.setattr(
            suite_run.VMInfo,
            "load",
            lambda name: SimpleNamespace(
                ip=f"10.0.0.{len(name)}",
                os_id="rocky9",
                ost_pi=False,
                disk_prealloc="",
            ),
        )
        return suite_run.SuiteTarget(
            "c2", "cluster", "c2-c1", ["c2-srv", "c2-c1"]
        )

    def test_start_sets_up_every_node_before_the_launch(
        self, cluster: suite_run.SuiteTarget, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import ltvm_pkg.cluster_failover as cf
        import ltvm_pkg.vm_commands as vc

        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        monkeypatch.setattr(suite_run, "_ensure_layout", lambda *a: None)
        monkeypatch.setattr(vc, "_os_family_for_vm", lambda vm, ctx="": "rhel")
        monkeypatch.setattr(suite_run.ClusterInfo, "load", lambda n: None)
        monkeypatch.setattr(cf, "require_no_moved_facets", lambda c, w: None)
        suite_run.start(cluster, RID, "sanity", census=True)
        setups = [c for c in guest.calls if c[2] == wait_census.script_text()]
        assert [(n, "echo exec" in c) for n, c, _ in setups] == [
            ("c2-srv", False),
            ("c2-c1", True),
        ]
        launch = guest.calls[-1]
        assert launch[0] == "c2-c1" and "keyctl session" in launch[1]
        assert launch[2] is not None and wait_census.MARK in launch[2]

    def test_collect_brings_every_node_back(
        self,
        cluster: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        rsyncs: list[list[str]] = []

        def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess:
            rsyncs.append(argv)
            if len(rsyncs) == 1:
                (tmp_path / "run.sh").write_text(wait_census.MARK + "\n")
            return subprocess.CompletedProcess(argv, 0, "", "")

        guest = FakeGuest()
        monkeypatch.setattr(suite_run.subprocess, "run", fake_run)
        monkeypatch.setattr(suite_run, "_ssh", guest)
        suite_run.collect(cluster, RID, tmp_path, debug_logs=True)
        assert [a[-1] for a in rsyncs[1:]] == [
            f"{tmp_path}/waits/c2-srv/",
            f"{tmp_path}/waits/c2-c1/",
        ]
        assert rsyncs[1][-2].endswith(f":{wait_census.ROOT}/{RID}/")
        assert [n for n, c, _ in guest.calls if "/stop" in c] == [
            "c2-srv",
            "c2-c1",
        ]
        guest.calls.clear()
        rsyncs.clear()
        suite_run.collect(cluster, RID, tmp_path, debug_logs=True, final=False)
        assert len(rsyncs) == 3 and guest.calls == []

    def test_a_plain_run_collects_no_census(
        self,
        cluster: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        rsyncs: list[list[str]] = []
        monkeypatch.setattr(
            suite_run.subprocess,
            "run",
            lambda argv, **kw: (
                rsyncs.append(argv)
                or subprocess.CompletedProcess(argv, 0, "", "")
            ),
        )
        suite_run.collect(cluster, RID, tmp_path, debug_logs=True)
        assert len(rsyncs) == 1

    def test_queue_passes_the_census_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ltvm_pkg import suite_queue as sq

        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run, "start", lambda *a, **kw: got.append(kw)
        )
        ops = sq.Ops({"wait_census": True}, Path("/q"))
        ops.kinds["q1"] = "single"
        ops.start("q1", {"suite": "sanity", "only": ["1"]}, "x.1")
        assert got[0]["census"] is True


# -- the report -------------------------------------------------------


def _cpu(busy_at: Any, lo: int = 1000, hi: int = 1100) -> str:
    """cpu.log for 2 CPUs: fully busy each second unless busy_at(t) is
    False, then fully idle."""
    out = ["# ncpu 2"]
    user = idle = 0
    for t in range(lo, hi + 1):
        out.append(f"{t}.0 {user} 0 0 {idle} 0 0 0 0")
        if busy_at(t):
            user += 200
        else:
            idle += 200
    return "\n".join(out) + "\n"


def _sleep(t0: float, t1: float, test: str, stack: str, cmd: str = "") -> str:
    return f"{t0}\t{t1}\t0\t{t1 - t0:g}\tsanity\t{test}\t42\t{stack}\t{cmd}"


def make_run(root: Path) -> Path:
    run = root / "jobs" / "sanity.1of1" / RID
    logs = run / "logs" / "2026-12-13" / "120000"
    logs.mkdir(parents=True)
    (run / "run.sh").write_text(f"#!/bin/bash\n{wait_census.MARK}\n")
    (run / "started").write_text("1000\n")
    (run / "done").write_text("rc=0\n")
    os.utime(run / "done", (1100, 1100))
    (logs / "results.yml").write_text(
        "Tests:\n-\n        name: sanity\n        SubTests:\n"
        "        -\n            name: test_1\n            status: PASS\n"
        "            duration: 30\n"
        "        -\n            name: test_2\n            status: FAIL\n"
        "            duration: 40\n"
    )
    (logs / "sanity.suite_log.n1.log").write_text(
        "== sanity test 1: one ===== 12:00:10 (1010)\nPASS 1 (30s)\n"
        "== sanity test 2: two ===== 12:00:50 (1050)\nFAIL 2 (40s)\n"
    )
    w = run / "waits" / "n1"
    w.mkdir(parents=True)
    (w / "role").write_text("exec\n")
    fw = (
        "wait_update_cond@test-framework.sh:3772<"
        "wait_update_facet@test-framework.sh:3800<"
        "test_1@sanity.sh:50<run_one@test-framework.sh:7900"
    )
    (w / "sleeps.log").write_text(
        "\n".join(
            [
                _sleep(1015, 1025, "test_1", fw),
                _sleep(1020, 1030, "test_1", "test_1@sanity.sh:55<run_one@x:1"),
                _sleep(1060, 1065, "test_2", "", "sleep 5"),
            ]
        )
        + "\n"
    )
    asleep = [(1015, 1030), (1060, 1065), (1070, 1080)]
    (w / "cpu.log").write_text(
        _cpu(lambda t: not any(a <= t < b for a, b in asleep))
    )
    # A server with no sleeps, idle whenever the client is.
    s = run / "waits" / "n2"
    s.mkdir()
    (s / "role").write_text("node\n")
    (s / "cpu.log").write_text(
        _cpu(lambda t: not any(a <= t < b for a, b in asleep))
    )
    return run


class TestSpans:
    def test_merges_and_measures(self) -> None:
        s = wait_report.Spans([(5, 10), (0, 2), (8, 12), (20, 20)])
        assert s.pairs() == [(0, 2), (5, 12)]
        assert s.length(0, 100) == 9
        assert s.length(1, 6) == 2
        assert s.length(11, 30) == 1

    def test_intersect(self) -> None:
        a = wait_report.Spans([(0, 10), (20, 30)])
        b = wait_report.Spans([(5, 25)])
        assert a.intersect(b).pairs() == [(5, 10), (20, 25)]


class TestParsing:
    def test_stack(self) -> None:
        fr = wait_report.parse_stack("a@test-framework.sh:12<main@x.sh:3")
        assert [(f.func, f.file, f.line) for f in fr] == [
            ("a", "test-framework.sh", 12),
            ("main", "x.sh", 3),
        ]
        assert wait_report.parse_stack("") == []

    def test_cpu(self) -> None:
        n, s = wait_report.parse_cpu(
            "# ncpu 4\n1.0 0 0 0 0 0 0 0 0\n2.0 100 0 0 300 0 0 0 0\nbad\n"
        )
        assert n == 4 and s == [(2.0, 1.0)]

    def test_asked(self) -> None:
        assert wait_report._asked("1 0.5 2m") == 121.5
        assert wait_report._asked("$x") == 0

    def test_site_kinds(self) -> None:
        def ev(stack: str, cmd: str = "") -> wait_report.Sleep:
            return wait_report.Sleep(
                "n",
                0,
                1,
                0,
                "1",
                "s",
                "t",
                1,
                wait_report.parse_stack(stack),
                cmd,
            )

        assert wait_report.site_of(
            ev("a@test-framework.sh:1<b@test-framework.sh:2<test_1@s.sh:3")
        ) == ("framework", "test-framework.sh:1", "a<b", "b")
        assert wait_report.site_of(ev("test_1@s.sh:3<run_one@x:1")) == (
            "test",
            "s.sh:3",
            "test_1",
            "",
        )
        assert wait_report.site_of(ev("", "sleep  5"))[:2] == (
            "command",
            "bash -c: sleep 5",
        )
        imp = ev("", "set -f; e=FULL\n\tst() { lctl get_param -n $1; }")
        assert wait_report.site_of(imp)[2:] == (
            "wait_import_state_cmd",
            "wait_import_state_cmd",
        )
        assert wait_report.tunable_of(imp, wait_report.Source(None)).startswith(
            "reconnect"
        )

    def test_tunable(self, tmp_path: Path) -> None:
        (tmp_path / "s.sh").write_text("x\n\tsleep $((TIMEOUT + 5))\n")
        src = wait_report.Source(tmp_path)

        def ev(stack: str) -> wait_report.Sleep:
            return wait_report.Sleep(
                "n",
                0,
                1,
                0,
                "1",
                "s",
                "t",
                1,
                wait_report.parse_stack(stack),
                "",
            )

        assert wait_report.tunable_of(ev("test_1@s.sh:2"), src).startswith(
            "obd_timeout"
        )
        assert wait_report.tunable_of(
            ev("_wait_recovery_complete@test-framework.sh:9"), src
        ).startswith("recovery window")
        assert wait_report.tunable_of(ev("test_1@s.sh:1"), src) == ""


class TestReport:
    def test_splits_a_run(self, tmp_path: Path) -> None:
        make_run(tmp_path)
        paths = wait_report.find_runs([tmp_path])
        assert len(paths) == 1
        run = wait_report.load_run(paths[0], 0.1)
        assert run.exec_node == "n1"
        assert [(w.name, w.lo, w.hi) for w in run.windows] == [
            ("test_1", 1010, 1041),
            ("test_2", 1050, 1091),
        ]
        rep = wait_report.analyse([run], wait_report.Source(None))
        assert rep["total"]["wall"] == 100
        assert rep["total"]["sleep"] == 20
        assert rep["total"]["other_idle"] == 10
        assert rep["total"]["busy"] == 70
        t1, t2 = rep["subtests"]
        assert (t1["sleep"], t1["other_idle"], t1["busy"]) == (15, 0, 16)
        assert (t2["sleep"], t2["other_idle"], t2["status"]) == (5, 10, "FAIL")
        assert rep["suites"]["sanity (outside subtests)"]["wall"] == 28
        kinds = {r["kind"]: r for r in rep["sites"]}
        assert (
            kinds["framework"]["chain"] == "wait_update_cond<wait_update_facet"
        )
        assert kinds["framework"]["subtests"] == 1
        assert kinds["command"]["site"] == "bash -c: sleep 5"
        assert rep["helpers"][0]["helper"] == "wait_update_facet"
        assert rep["sleep_by_kind"] == {
            "framework": 10,
            "test": 10,
            "command": 5,
        }

    def test_setup_sleeps_count_outside_the_suites_subtests(
        self, tmp_path: Path
    ) -> None:
        run = make_run(tmp_path)
        with open(run / "waits" / "n1" / "sleeps.log", "a") as f:
            f.write(
                _sleep(1002, 1004, "", "clients_up@x:1").replace(
                    "\tsanity\t", "\tauster\t"
                )
                + "\n"
            )
        r = wait_report.load_run(run, 0.1)
        rep = wait_report.analyse([r], wait_report.Source(None))
        row = next(x for x in rep["sites"] if x["site"] == "x:1")
        assert row["by_suite"] == {"sanity (outside subtests)": 2}
        assert row["suites"] == ["sanity"]
        fw = next(x for x in rep["sites"] if x["kind"] == "framework")
        assert fw["by_suite"] == {"sanity": 10}

    def test_busy_server_keeps_seconds_busy(self, tmp_path: Path) -> None:
        run = make_run(tmp_path)
        (run / "waits" / "n2" / "cpu.log").write_text(_cpu(lambda t: True))
        r = wait_report.load_run(run, 0.1)
        rep = wait_report.analyse([r], wait_report.Source(None))
        assert rep["total"]["other_idle"] == 0
        assert rep["total"]["sleep"] == 20

    def test_command_prints_and_writes_json(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        make_run(tmp_path)
        out = tmp_path / "w.json"
        args = argparse.Namespace(
            dirs=[str(tmp_path)],
            source=None,
            idle_cpu=0.1,
            top=10,
            output=str(out),
            json=False,
        )
        assert wait_report.cmd_suite_waits(args) == 0
        text = capsys.readouterr().out
        assert text.startswith("1 run(s), 0.03 h of wall time: 20% in sleeps")
        assert "wait_update_facet" in text
        import json

        assert json.loads(out.read_text())["total"]["wall"] == 100

    def test_no_runs(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        args = argparse.Namespace(
            dirs=[str(tmp_path)], source=None, idle_cpu=0.1, top=10, output=None
        )
        assert wait_report.cmd_suite_waits(args) == 1
        assert "--wait-census" in capsys.readouterr().err
