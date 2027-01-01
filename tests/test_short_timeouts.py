"""--short-timeouts: patch-level timeouts for `suite run` and `suite queue`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_base, queue_command, queue_ops, suite_run
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
from tests.test_suite_run import (  # noqa: F401  (vm_target is a fixture)
    FakeGuest,
    _auster_line,
    _run_args,
    vm_target,
)


class TestNodeCommand:
    def test_writes_and_removes_the_options_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conf = tmp_path / "ltvm-short-timeouts.conf"
        monkeypatch.setattr(suite_run, "SHORT_TIMEOUTS_CONF", str(conf))
        on = subprocess.run(["bash", "-c", suite_run.timeouts_command(True)])
        assert on.returncode == 0
        assert conf.read_text() == "options ptlrpc ldlm_enqueue_min=20\n"
        off = subprocess.run(["bash", "-c", suite_run.timeouts_command(False)])
        assert off.returncode == 0 and not conf.exists()

    def test_a_file_it_cannot_write_is_its_own_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conf = tmp_path / "missing" / "x.conf"
        monkeypatch.setattr(suite_run, "SHORT_TIMEOUTS_CONF", str(conf))
        r = subprocess.run(
            ["bash", "-c", suite_run.timeouts_command(True)],
            capture_output=True,
        )
        assert r.returncode == suite_run.SHORT_TIMEOUTS_RC

    def test_boot_ids_stops_on_that_status(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def ssh(node: str, cmd: str, **kw: Any) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess([], 3, "", "read-only")

        monkeypatch.setattr(suite_run, "_ssh", ssh)
        with pytest.raises(RuntimeError, match="co1-mds.*read-only"):
            suite_run.boot_ids(["co1-mds"], before="x")

    def test_recovery_timeout_is_added_unless_given(self) -> None:
        assert suite_run.short_timeouts_env(["A=1"]) == [
            "A=1",
            "RECOVERY_TIMEOUT=5",
        ]
        assert suite_run.short_timeouts_env(["RECOVERY_TIMEOUT=7"]) == [
            "RECOVERY_TIMEOUT=7"
        ]


class TestRun:
    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        **kw: Any,
    ) -> FakeGuest:
        guest = FakeGuest()
        monkeypatch.setattr(suite_run, "_ssh", guest)
        monkeypatch.setattr(
            suite_run.vm_claim, "require_all", lambda vms, verb: None
        )
        assert suite_run.cmd_suite_run(_run_args(**kw)) == 0
        return guest

    def test_every_node_gets_the_options_and_auster_the_env(
        self,
        vm_target: suite_run.SuiteTarget,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vm_target.nodes = ["co1-single", "co1-oss"]
        guest = self._run(monkeypatch, short_timeouts=True, env=["A=1"])
        boot = [
            (n, c)
            for n, c, _ in guest.calls
            if c.endswith(f"cat {suite_run.BOOT_ID}")
        ]
        assert [n for n, _ in boot] == ["co1-single", "co1-oss"]
        assert all(suite_run.timeouts_command(True) in c for _, c in boot)
        stdin = guest.calls[-1][2]
        assert stdin is not None
        assert suite_run.SHORT_TIMEOUTS_MARK in stdin.splitlines()
        assert _auster_line(stdin).startswith(
            "A=1 RECOVERY_TIMEOUT=5 LTVM_TRIM_TARGETS=1 bash "
        )

    def test_a_default_run_removes_the_options(
        self,
        vm_target: suite_run.SuiteTarget,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        guest = self._run(monkeypatch)
        boot = [
            c
            for _, c, _ in guest.calls
            if c.endswith(f"cat {suite_run.BOOT_ID}")
        ]
        assert boot and all(
            suite_run.timeouts_command(False) in c for c in boot
        )
        stdin = guest.calls[-1][2]
        assert stdin is not None
        assert suite_run.SHORT_TIMEOUTS_MARK not in stdin
        assert "RECOVERY_TIMEOUT" not in stdin

    def test_a_short_run_is_not_learned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "run.sh").write_text(
            suite_run.run_script(
                "r",
                "/usr/lib64/lustre",
                "sanity",
                suite_run.RunOptions(short_timeouts=True),
            )
        )
        (tmp_path / "results.yml").write_text("garbage")

        def boom(*a: Any, **kw: Any) -> None:
            raise AssertionError("parsed a short-timeout run")

        monkeypatch.setattr(suite_run, "_results_files", boom)
        assert suite_run.learn(tmp_path, {"kind": "single"}) == 0


class TestQueue:
    def test_config_records_it_and_start_passes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_parser_coverage import ltvm
        from tests.test_suite_plan import _script, _tree

        tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(tree),
                "--short-timeouts",
            ]
        )
        cfg = queue_command.config_from_args(args)
        assert cfg["short_timeouts"] is True
        args = ltvm.build_parser().parse_args(
            ["suite", "queue", "sanity", "--lustre-tree", str(tree)]
        )
        assert queue_command.config_from_args(args)["short_timeouts"] is False

        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: got.append(vars(options)),
        )
        ops = queue_ops.Ops(cfg, tmp_path)
        ops.start("tt-q1", Job(id="1", suite="sanity", tests=None), "sanity.1")
        assert got[0]["short_timeouts"] is True

    def test_resume_keeps_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests.test_parser_coverage import ltvm

        q = tmp_path / "q"
        q.mkdir()
        (q / queue_base.STATE).write_text(
            json.dumps({"config": {"short_timeouts": True}, "jobs": []})
        )
        seen: list[dict[str, Any]] = []

        def run(queue: sq.Queue, held: Any) -> int:
            seen.append(queue.ops.cfg)
            return 0

        monkeypatch.setattr(queue_command, "_lock", lambda d: None)
        monkeypatch.setattr(queue_command, "prepare_resume", lambda queue: None)
        monkeypatch.setattr(queue_command, "_run", run)
        monkeypatch.setattr(sq.Queue, "__init__", _fake_init)
        args = ltvm.build_parser().parse_args(
            ["suite", "queue", "--resume", str(q)]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        assert seen[0]["short_timeouts"] is True


def _fake_init(
    self: sq.Queue, qdir: Path, state: dict, ops: queue_ops.Ops, use_json: bool
) -> None:
    self.ops = ops

    def log(msg: str) -> None:
        pass

    self.log = log  # type: ignore[method-assign]
