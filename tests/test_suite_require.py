"""suite run's requested subtests: resolving an explicit selection,
joining it to results, the framework rows, and --require.

only-some-skip.yml and only-all-skip.yml are auster's results from a
single rocky9 VM for sanity --only '0a 24H 77n 100 99999' and
--only '24H 100 99999': 24H and 100 skip there, 99999 has no row."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import suite_require, suite_run
from tests.test_suite_run import RID, FakeGuest, _run_args, vm_target

__all__ = ["vm_target"]

FIXTURES = Path(__file__).parent / "fixtures" / "suite"
SOME_SKIP = FIXTURES / "only-some-skip.yml"
ALL_SKIP = FIXTURES / "only-all-skip.yml"
WHOLE = FIXTURES / "results.yml"

# sanity's run order, cut down: a group with a bare number (185 and
# 185a), lettered ones without one (24A, 24H), and numbers to span.
LISTED = ["0a", "0b", "24A", "24H", "77n", "100", "101", "185", "185a", "200"]

RESULTS_HEAD = """Tests:
-
        name: sanity
        description: auster sanity
        SubTests:
"""


def _row(name: str, status: str | None, error: str = "") -> str:
    out = f"        -\n            name: test_{name}\n"
    if status:
        out += (
            f"            status: {status}\n            duration: 1\n"
            f"            return_code: 0\n            error: '{error}'\n"
        )
    return out


def _results(*rows: str) -> str:
    return RESULTS_HEAD + "".join(rows)


def _place(root: Path, text_or_file: str | Path) -> Path:
    logs = root / "logs" / "2026-12-18" / "010508"
    logs.mkdir(parents=True)
    if isinstance(text_or_file, Path):
        shutil.copy(text_or_file, logs / "results.yml")
    else:
        (logs / "results.yml").write_text(text_or_file)
    return root


def _req(only: str, listed: list[str] | None = LISTED, **sel: str) -> dict:
    return suite_require.resolve("sanity", {"only": only, **sel}, listed)


def _by_name(report: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    return {t["name"]: (t["result"], t.get("reason")) for t in report["tests"]}


class TestFrameworkRows:
    def test_setup_and_cleanup_are_not_counted_as_passes(
        self, tmp_path: Path
    ) -> None:
        s = suite_run.summarize(_place(tmp_path, ALL_SKIP))
        assert s["counts"] == {"SKIP": 2}
        assert s["framework"] == {"PASS": 2}
        assert s["failures"] == []

    def test_requested_and_framework_apart(self, tmp_path: Path) -> None:
        s = suite_run.summarize(_place(tmp_path, SOME_SKIP))
        assert s["counts"] == {"PASS": 2, "SKIP": 2}
        assert s["framework"] == {"PASS": 2}

    def test_a_failed_setup_is_still_a_failure(self, tmp_path: Path) -> None:
        s = suite_run.summarize(
            _place(tmp_path, _results(_row("setup", "FAIL", "mount failed")))
        )
        assert s["counts"] == {}
        assert [f["name"] for f in s["failures"]] == ["test_setup"]
        assert suite_run.failed(suite_run.RunStatus(RID, "done", rc=0), s)


class TestSelection:
    def test_none_without_only(self) -> None:
        assert (
            suite_require.selection("sanity", None, "39r", "1", "60", [])
            is None
        )

    def test_only_and_suite_only_from_env(self) -> None:
        sel = suite_require.selection(
            "sanity-pfl",
            "1",
            None,
            None,
            None,
            ["SANITY_PFL_ONLY=2+3", "SANITY_PFL_EXCEPT=3"],
        )
        assert sel == {"only": "1 2+3", "except": "3"}


class TestResolve:
    def test_names_groups_and_unknown_words(self) -> None:
        r = _req("0a 24H 185 99999 test_200")
        assert r["tests"] == ["0a", "24H", "185", "185a", "200"]
        assert r["unknown"] == ["99999"]

    def test_framework_number_span(self) -> None:
        # ONLY=100-185: every subtest whose number is in the span.
        assert _req("100-185")["tests"] == ["100", "101", "185", "185a"]

    def test_except_and_the_span_narrow_it(self) -> None:
        r = _req("0a 0b 24A 24H 200", **{"except": "0b", "stop_at": "77n"})
        assert r["tests"] == ["0a", "24A", "24H"]

    def test_an_unlistable_suite_takes_words_as_they_are(self) -> None:
        r = _req("0a 185", listed=None)
        assert r["tests"] == ["0a", "185"]
        assert r["unknown"] == []
        assert r["listed"] is False


class TestJudge:
    def _judge(self, tmp_path: Path, requested: dict, results: Any) -> dict:
        root = _place(tmp_path, results)
        suite_require.save(root, requested)
        report = suite_run.summarize(root)["requested"]
        assert report is not None
        return report

    def test_pass_skip_and_typo(self, tmp_path: Path) -> None:
        report = self._judge(tmp_path, _req("0a 24H 77n 100 99999"), SOME_SKIP)
        assert _by_name(report) == {
            "0a": ("passed", None),
            "24H": ("skipped", "needs >= 2 MDTs"),
            "77n": ("passed", None),
            "100": ("skipped", "useless for local single node setup"),
            "99999": ("missing", "sanity has no such subtest"),
        }
        assert report["counts"] == {
            "passed": 2,
            "failed": 0,
            "skipped": 2,
            "missing": 1,
        }
        assert [t["name"] for t in report["not_passed"]] == [
            "24H",
            "100",
            "99999",
        ]

    def test_nothing_requested_passed(self, tmp_path: Path) -> None:
        report = self._judge(tmp_path, _req("24H 100 99999"), ALL_SKIP)
        assert report["counts"]["passed"] == 0
        assert len(report["not_passed"]) == 3

    def test_a_run_that_stopped_early(self, tmp_path: Path) -> None:
        report = self._judge(
            tmp_path,
            _req("0a 185 200"),
            _results(
                _row("setup", "PASS"),
                _row("0a", "PASS"),
                _row("185", "FAIL", "oops"),
                _row("185a", None),
            ),
        )
        assert _by_name(report) == {
            "0a": ("passed", None),
            "185": ("failed", "oops"),
            "185a": ("failed", "unfinished: the suite stopped during it"),
            "200": ("missing", "no result: the run ended before it"),
        }

    def test_unlisted_words_match_rows_the_framework_ran(
        self, tmp_path: Path
    ) -> None:
        report = self._judge(
            tmp_path,
            _req("185 300", listed=None),
            _results(_row("185", "PASS"), _row("185a", "PASS")),
        )
        assert _by_name(report)["185"] == ("passed", None)
        assert _by_name(report)["300"][0] == "missing"

    def test_a_selection_with_nothing_left(self, tmp_path: Path) -> None:
        report = self._judge(
            tmp_path, _req("0a", **{"except": "0a"}), SOME_SKIP
        )
        assert report["counts"]["missing"] == 1

    def test_a_whole_suite_run_requests_nothing(self, tmp_path: Path) -> None:
        s = suite_run.summarize(_place(tmp_path, WHOLE))
        assert s["requested"] is None
        assert suite_require.unmet(s["requested"], "pass") == []


class TestUnmet:
    def test_modes(self, tmp_path: Path) -> None:
        root = _place(tmp_path, SOME_SKIP)
        suite_require.save(root, _req("0a 24H 77n 100"))
        report = suite_run.summarize(root)["requested"]
        assert [t["name"] for t in suite_require.unmet(report, "pass")] == [
            "24H",
            "100",
        ]
        assert suite_require.unmet(report, "ran") == []

    def test_ran_still_wants_a_row(self, tmp_path: Path) -> None:
        root = _place(tmp_path, SOME_SKIP)
        suite_require.save(root, _req("0a 24H 99999"))
        report = suite_run.summarize(root)["requested"]
        assert [t["name"] for t in suite_require.unmet(report, "ran")] == [
            "99999"
        ]


class TestDeployedScripts:
    def test_reads_the_script_and_its_ltsh_files(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        tests = tmp_path / "guest" / "tests"
        (tests / "sanity.d").mkdir(parents=True)
        (tests / "sanity.sh").write_text(
            "run_test 0a 'a'\nrun_test 0b 'b'\nrun_test 2 'c'\n"
        )
        (tests / "sanity.d" / "one.ltsh").write_text("test_1() {\n}\n")
        (tests / "sanity-wrap.sh").write_text("${LUSTRE}/tests/sanity.sh\n")

        def guest(node, command, *, stdin=None, timeout=60):  # type: ignore[no-untyped-def]
            command = command.replace("/usr/lib64/lustre/tests", str(tests))
            return subprocess.run(
                ["bash", "-c", command], capture_output=True, text=True
            )

        monkeypatch.setattr(suite_run, "_ssh", guest)
        assert suite_run.deployed_subtests(vm_target, "sanity") == [
            "0a",
            "0b",
            "1",
            "2",
        ]
        assert suite_run.deployed_subtests(vm_target, "sanity-wrap") == [
            "0a",
            "0b",
            "1",
            "2",
        ]
        assert suite_run.deployed_subtests(vm_target, "nosuch") is None

    def test_ignores_a_path_outside_the_tests_dir(self, tmp_path: Path) -> None:
        text = (
            "\n@@ltvm-script ../evil.sh\nrun_test 1 x\n"
            "\n@@ltvm-script ..\nrun_test 1 x\n"
        )
        assert suite_run.parse_scripts(text, tmp_path) == 0
        assert not (tmp_path.parent / "evil.sh").exists()


def _wait_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    results: Path,
    listed: list[str] | None = LISTED,
    rc: int = 0,
) -> FakeGuest:
    guest = FakeGuest()
    monkeypatch.setattr(suite_run, "_ssh", guest)
    monkeypatch.setattr(
        suite_run.vm_claim, "require_all", lambda vms, verb: None
    )
    monkeypatch.setattr(suite_run, "deployed_subtests", lambda t, suite: listed)
    monkeypatch.chdir(tmp_path)
    states = iter([[], [suite_run.RunStatus(RID, "done", rc=rc)]])
    monkeypatch.setattr(
        suite_run, "query", lambda t, rid=None, **kw: next(states)
    )

    def fake_collect(
        t: Any,
        run_id: str,
        dest: Path,
        debug_logs: bool = False,
        final: bool = True,
    ) -> None:
        _place(dest, results)

    monkeypatch.setattr(suite_run, "collect", fake_collect)
    monkeypatch.setattr(suite_run, "learn", lambda *_, **__: 0)
    return guest


def _args(**kw: Any) -> argparse.Namespace:
    return _run_args(**{"wait": True, "require": None, **kw})


class TestCmdRun:
    def test_by_default_every_requested_subtest_must_pass(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        guest = _wait_run(monkeypatch, tmp_path, SOME_SKIP)
        rc = suite_run.cmd_suite_run(_args(only=["0a 24H 77n 100 99999"]))
        assert rc == suite_run.EXIT_UNMET
        out = capsys.readouterr()
        assert "--require pass: 3 requested subtest(s) not met; exit 5" in (
            out.out
        )
        assert "warning: sanity has no subtest 99999" in out.err
        assert "2 pass, 0 fail, 2 skip" in out.out
        assert "requested: 2 of 5 passed" in out.out
        assert "3 requested subtest(s) did not pass" in out.out
        assert "24H skipped (needs >= 2 MDTs)" in out.out
        assert "99999 missing (sanity has no such subtest)" in out.out
        # Saved in the run, for a later `suite collect`.
        saved = [
            json.loads(stdin)
            for _, cmd, stdin in guest.calls
            if cmd.endswith("/requested.json") and stdin
        ]
        assert saved and saved[0]["tests"] == ["0a", "24H", "77n", "100"]

    def test_require_none_only_reports(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _wait_run(monkeypatch, tmp_path, SOME_SKIP)
        rc = suite_run.cmd_suite_run(
            _args(only=["0a 24H 77n 100 99999"], require="none")
        )
        assert rc == suite_run.EXIT_OK
        out = capsys.readouterr().out
        assert "3 requested subtest(s) did not pass" in out
        assert "exit 5" not in out

    def test_json_names_what_did_not_pass(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _wait_run(monkeypatch, tmp_path, ALL_SKIP)
        rc = suite_run.cmd_suite_run(
            _args(only=["24H 100 99999"], json=True, require="none")
        )
        assert rc == suite_run.EXIT_OK
        data = json.loads(capsys.readouterr().out)
        assert data["counts"] == {"SKIP": 2}
        assert data["framework"] == {"PASS": 2}
        assert data["requested"]["counts"]["passed"] == 0
        assert [t["name"] for t in data["requested"]["not_passed"]] == [
            "24H",
            "100",
            "99999",
        ]
        assert data["require"] == "none" and data["unmet"] == []

    def test_require_fails_with_its_own_code(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _wait_run(monkeypatch, tmp_path, ALL_SKIP)
        rc = suite_run.cmd_suite_run(
            _args(only=["24H 100 99999"], json=True, require="pass")
        )
        assert rc == suite_run.EXIT_UNMET
        data = json.loads(capsys.readouterr().out)
        assert data["require"] == "pass"
        assert [t["name"] for t in data["unmet"]] == ["24H", "100", "99999"]

    def test_require_ran_accepts_skips(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _wait_run(monkeypatch, tmp_path, SOME_SKIP)
        rc = suite_run.cmd_suite_run(
            _args(only=["0a 24H 77n 100"], require="ran")
        )
        assert rc == suite_run.EXIT_OK

    def test_require_ran_refuses_a_missing_subtest(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _wait_run(monkeypatch, tmp_path, SOME_SKIP)
        rc = suite_run.cmd_suite_run(
            _args(only=["0a 24H 77n 100 99999"], require="ran")
        )
        assert rc == suite_run.EXIT_UNMET
        assert "--require ran: 1 requested subtest(s) not met; exit 5" in (
            capsys.readouterr().out
        )

    def test_require_pass_met(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _wait_run(monkeypatch, tmp_path, SOME_SKIP)
        rc = suite_run.cmd_suite_run(_args(only=["0a 77n"], require="pass"))
        assert rc == suite_run.EXIT_OK

    def test_a_failure_stays_an_error(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _wait_run(monkeypatch, tmp_path, ALL_SKIP, rc=1)
        rc = suite_run.cmd_suite_run(_args(only=["24H"]))
        assert rc == suite_run.EXIT_ERROR

    def test_a_range_run_is_as_before(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _wait_run(monkeypatch, tmp_path, ALL_SKIP)
        rc = suite_run.cmd_suite_run(_args(start_at="24H", stop_at="100"))
        assert rc == suite_run.EXIT_OK

    @pytest.mark.parametrize("endpoint", ["start_at", "stop_at"])
    def test_a_range_refuses_an_unknown_endpoint(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        endpoint: str,
    ) -> None:
        guest = _wait_run(monkeypatch, tmp_path, ALL_SKIP)
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_args(**{endpoint: "99999"}))
        flag = endpoint.replace("_", "-")
        assert f"--{flag} 99999" in capsys.readouterr().err
        assert not any("run.sh" in c for _, c, _ in guest.calls)

    def test_a_whole_suite_run_is_as_before(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        guest = _wait_run(monkeypatch, tmp_path, ALL_SKIP)
        assert suite_run.cmd_suite_run(_args(json=True)) == suite_run.EXIT_OK
        data = json.loads(capsys.readouterr().out)
        assert data["requested"] is None
        assert not any("requested.json" in c for _, c, _ in guest.calls)

    def test_require_needs_only(self) -> None:
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(_args(require="pass", start_at="5"))

    def test_require_needs_wait(self) -> None:
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(
                _run_args(only=["0a"], require="pass", wait=False)
            )

    def test_require_none_goes_with_anything(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        _wait_run(monkeypatch, tmp_path, ALL_SKIP)
        assert (
            suite_run.cmd_suite_run(_args(require="none")) == suite_run.EXIT_OK
        )

    def test_collect_reports_the_saved_selection(
        self,
        vm_target: suite_run.SuiteTarget,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(suite_run, "_ssh", FakeGuest())
        monkeypatch.setattr(
            suite_run,
            "query",
            lambda t, rid=None, **kw: [suite_run.RunStatus(RID, "done", rc=0)],
        )

        def fake_collect(
            t: Any,
            run_id: str,
            dest: Path,
            debug_logs: bool = False,
            final: bool = True,
        ) -> None:
            _place(dest, ALL_SKIP)
            suite_require.save(dest, _req("24H 100"))

        monkeypatch.setattr(suite_run, "collect", fake_collect)
        monkeypatch.setattr(suite_run, "learn", lambda *_, **__: 0)
        args = argparse.Namespace(
            target="co1-single",
            run_id=RID,
            results_dir=str(tmp_path / "out"),
            json=False,
        )
        assert suite_run.cmd_suite_collect(args) == suite_run.EXIT_OK
        assert "requested: 0 of 2 passed" in capsys.readouterr().out
