"""Regression coverage for file headers, scheduling and guest preflight."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    ltsh_header,
    ltsh_placement,
    ltsh_preflight,
    random_order,
    suite_plan,
    suite_queue,
    suite_run,
    suite_shape,
    target_config,
)
from tests.test_ltsh_headers import _file, _req
from tests.test_ltsh_headers import lustre_tests as lustre_tests
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _tree


def _queue(tree: Path, *args: str) -> Any:
    return ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "--lustre-tree",
            str(tree),
            "--no-fork",
            "--no-ci",
            *args,
        ]
    )


def test_exclusions_survive_planning_and_collection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _tree(
        tmp_path,
        {
            "broken.sh": "complete_test 0\n",
            "broken.d/test_1.ltsh": _file("# typo: no", "1"),
            "mixed.sh": "complete_test 0\n",
            "mixed.d/test_1.ltsh": _file("# always_except: LU-1", "1"),
            "mixed.d/test_2.ltsh": _file("# keywords: [fixture]", "2"),
        },
    )
    args = _queue(tree, "broken", "mixed", "--dry-run", "--json")
    assert suite_queue.cmd_suite_queue(args) == 1
    report = json.loads(capsys.readouterr().out)
    assert [(j["suite"], j["tests"]) for j in report["jobs"]] == [
        ("mixed", ["2"])
    ]
    assert [(r["suite"], r["status"]) for r in report["excluded"]] == [
        ("broken", "FAIL"),
        ("mixed", "SKIP"),
    ]
    assert "unknown key 'typo'" in report["excluded"][0]["reason"]

    def run(queue: suite_queue.Queue) -> None:
        assert [j["suite"] for j in queue.jobs()] == ["mixed"]
        for job in queue.jobs():
            job["attempts"].append({"vm": "stub", "verdict": "skip"})
            job["state"] = "done"

    monkeypatch.setattr(suite_queue.Queue, "run", run)
    monkeypatch.setattr(suite_queue.Ops, "exists", lambda *_: False)
    qdir = tmp_path / "queue"
    args = _queue(tree, "broken", "mixed", "--queue-dir", str(qdir), "--json")
    assert suite_queue.cmd_suite_queue(args) == 1
    summary = json.loads((qdir / "summary.json").read_text())
    rows = json.loads((qdir / "pre-run-results.json").read_text())
    assert summary["excluded"] == rows == report["excluded"]
    assert summary["failures"][0]["status"] == "FAIL"
    assert {s["suite"]: (s["fail"], s["skip"]) for s in summary["suites"]} == {
        "mixed": (0, 1),
        "broken": (1, 0),
    }
    assert summary["result"] == "fail"


def test_all_excluded_and_verbose_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(
        tmp_path,
        {
            "empty.sh": "complete_test 0\n",
            "empty.d/test_1.ltsh": _file("# always_except: LU-1", "1"),
            "empty.d/test_2.ltsh": _file("# always_except: LU-2", "2"),
        },
    )
    assert suite_queue.cmd_suite_queue(_queue(tree, "empty", "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "2 pre-run skips" in out and "all selected subtests left out" in out
    assert "LU-1" not in out
    assert (
        suite_queue.cmd_suite_queue(_queue(tree, "empty", "--dry-run", "-v"))
        == 0
    )
    out = capsys.readouterr().out
    assert "SKIP empty 1: LU-1" in out and "SKIP empty 2: LU-2" in out


def test_named_order_and_range(tmp_path: Path) -> None:
    tree = _tree(
        tmp_path,
        {
            "mixed.sh": (
                "# ----\nLTSH_ORDER=(\n bonnie 4 # comment with )\n"
                " _run2 iozone\n)\nrun_test 4 four\n"
            ),
            "mixed.d/test_bonnie.ltsh": _file("# duration: 1", "bonnie"),
            "mixed.d/test__run2.ltsh": _file("# duration: 1", "_run2"),
            "mixed.d/test_iozone.ltsh": _file("# duration: 1", "iozone"),
            "mixed.d/test_unlisted.ltsh": _file("# duration: 1", "unlisted"),
            "wrapper.sh": 'LTSH_SUITE=mixed\n$LUSTRE/tests/mixed.sh "$@"\n',
        },
    )
    headers, errors = ltsh_header.read(tree, "mixed")
    assert not errors and not headers["iozone"].errors
    assert headers["unlisted"].errors == ["missing from LTSH_ORDER"]
    order = suite_plan.list_subtests(tree, "wrapper")
    assert order == ["bonnie", "4", "_run2", "iozone", "unlisted"]
    assert suite_plan.select(order, ["4..iozone"], "wrapper") == [
        "4",
        "_run2",
        "iozone",
    ]


def test_guest_tools_mpi_and_missing_stays_on_the_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def debugfs(*args: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
        assert "ls -p /usr/lib64/openmpi/bin" in kw["input"]
        assert "ls -p /usr/lib64/mpi/gcc/openmpi4/bin" in kw["input"]
        return subprocess.CompletedProcess(args, 0, "/12/100755/0/0/mpirun/\n")

    with monkeypatch.context() as image_patch:
        image_patch.setattr(
            ltsh_placement.shutil, "which", lambda _: "/stub/debugfs"
        )
        image_patch.setattr(ltsh_placement.subprocess, "run", debugfs)
        commands = ltsh_placement._image_commands(tmp_path / "guest.ext4")
    assert commands == {"mpirun"}

    tree = _tree(
        tmp_path,
        {
            "fixture.sh": "complete_test 0\n",
            "fixture.d/test_1.ltsh": _req(
                "tools", "[mpirun, fixture_missing_tool]", "1"
            ),
            "fixture.d/test_2.ltsh": _req("pagesize", "'== 64K'", "2"),
        },
    )
    args = _queue(tree, "fixture", "--dry-run", "--json")
    assert suite_queue.cmd_suite_queue(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["jobs"][0]["shape"] == "single"
    assert report["jobs"][0]["header_checks"] == {"1": {"tools": "unknown"}}
    assert report["excluded"][0]["subtest"] == "2"
    assert all(
        not spec.get("target") for spec in report["config"]["shapes"].values()
    )


def test_linux_version_does_not_choose_another_target(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": "complete_test 0\n",
            "fixture.d/test_1.ltsh": _req("linux_version", "6.12"),
        },
    )
    args = ["suite", "needs", "fixture", "--lustre-tree", str(tree), "--json"]
    default_args = ltvm.build_parser().parse_args(args)
    assert default_args.func(default_args) == 1
    default = json.loads(capsys.readouterr().out)["subtests"][0]
    assert default["target"] == "rocky9" and default["result"] == "cannot place"
    selected = ltvm.build_parser().parse_args([*args, "--target", "rocky10"])
    assert selected.func(selected) == 0
    row = json.loads(capsys.readouterr().out)["subtests"][0]
    assert row["target"] == "rocky10" and row["result"] == "run"


@pytest.mark.parametrize("converted", [False, True])
def test_shuffle_replays_before_suite_setup_boundary(
    tmp_path: Path,
    lustre_tests: Path,
    converted: bool,
) -> None:
    script = (
        'ltsh_run_before 4\nprintf "SETUP\\n"\nrun_test 4 four\n'
        if converted
        else "run_test 1 one\nrun_test 2 two\nrun_test 3 three\n"
        'ltsh_run_before 4\nprintf "SETUP\\n"\nrun_test 4 four\nrun_test 5 five\n'
    )
    tree = _tree(
        tmp_path,
        {
            "demo.sh": script,
            **(
                {
                    "demo.d/test_1.ltsh": _file("# modifies: [mount]", "1"),
                    "demo.d/test_2.ltsh": _file("# observes: [stats]", "2"),
                    "demo.d/test_3.ltsh": _file("# duration: 1", "3"),
                    "demo.d/test_5.ltsh": _file(
                        "# start: stopped\n# fsck: each", "5"
                    ),
                }
                if converted
                else {}
            ),
        },
    )
    tests = tree / "lustre" / "tests"
    (tests / "ltsh.awk").symlink_to(lustre_tests / "ltsh.awk")
    hook = tmp_path / "random.sh"
    hook.write_text(random_order.HOOK)
    stub = r"""
export LUSTRE=$1 TESTSUITE=demo LTVM_RANDOM_SUITE=demo LTVM_RANDOM_SEED=3
log() { :; }
run_test() { echo "TEST $1"; }
complete_test() { :; }
. "$2"
ltsh_init
. "$3"
. "$LUSTRE/tests/demo.sh"
complete_test 0
"""
    result = subprocess.run(
        [
            "bash",
            "-c",
            stub,
            "stub",
            str(tests.parent),
            str(lustre_tests / "ltsh.sh"),
            str(hook),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    lines = [
        line
        for line in result.stdout.splitlines()
        if line.startswith(("TEST ", "SETUP"))
    ]
    tail = (
        ["4", "5"] if converted else random_order.order(3, "demo", ["4", "5"])
    )
    assert lines == [
        *(f"TEST {n}" for n in random_order.order(3, "demo", ["1", "2", "3"])),
        "SETUP",
        *(f"TEST {n}" for n in tail),
    ]


def test_fills_group_without_fresh_vms_and_fitting_memory_is_ordinary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(suite_shape, "kdump_mem", lambda: 0)
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": "complete_test 0\n",
            "fixture.d/test_1.ltsh": _req("memory", "1G", "1"),
            "fixture.d/test_2.ltsh": _req("free_space", "1M", "2"),
            "fixture.d/test_3.ltsh": _file("# fills: [ost]\n# slow: true", "3"),
            **{
                f"fixture.d/test_{n}.ltsh": _file("# fills: [ost]", str(n))
                for n in range(4, 394)
            },
        },
    )
    args = _queue(
        tree, "fixture", "--dry-run", "--json", "--chunk-minutes", "90"
    )
    assert suite_queue.cmd_suite_queue(args) == 0
    plan = json.loads(capsys.readouterr().out)
    clean = [j for j in plan["jobs"] if j.get("reformat")]
    assert len(clean) == 1 and len(clean[0]["tests"]) == 390
    assert not clean[0].get("fresh")
    assert [j["tests"] for j in plan["jobs"] if not j.get("reformat")] == [
        ["1", "2"]
    ]
    assert [(r["subtest"], r["status"]) for r in plan["excluded"]] == [
        ("3", "SKIP")
    ]
    script = suite_run.run_script(
        "fixture-t", "/stub", "fixture", reformat_after=True
    )
    assert "if ! CLEANUP_DM_DEV=true formatall" in script
    assert "-H" in script


def test_target_registry_names_are_cached_and_refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = tmp_path / "targets.yaml"
    registry.write_text("targets: { first: {} }")
    monkeypatch.setattr(target_config, "TARGETS_YAML", registry)
    monkeypatch.setattr(target_config, "local_target_dirs", list)
    original = target_config._load_registry
    reads = []

    def load() -> dict[str, Any]:
        reads.append(True)
        return original()

    monkeypatch.setattr(target_config, "_load_registry", load)
    assert (
        target_config.list_targets()
        == target_config.list_targets()
        == ["first"]
    )
    assert len(reads) == 1
    stamp = registry.stat().st_mtime_ns + 1_000_000
    registry.write_text("targets: { second: {} }")
    os.utime(registry, ns=(stamp, stamp))
    assert target_config.list_targets() == ["second"]
    assert len(reads) == 2


def test_conflicting_backends_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": "complete_test 0\n",
            "fixture.d/test_1.ltsh": _file(
                "# requires:\n#   mds1_fstype: ldiskfs\n#   ost1_fstype: zfs"
            ),
        },
    )
    assert (
        suite_queue.cmd_suite_queue(
            _queue(tree, "fixture", "--dry-run", "--json")
        )
        == 0
    )
    row = json.loads(capsys.readouterr().out)["excluded"][0]
    assert row["status"] == "SKIP" and "ost1_fstype" in row["reason"]


def test_deployed_preflight_is_warning_only_and_fast(
    tmp_path: Path,
    lustre_tests: Path,
) -> None:
    tests = tmp_path / "tests"
    fragments = tests / "probe.d"
    fragments.mkdir(parents=True)
    (tests / "ltsh.awk").symlink_to(lustre_tests / "ltsh.awk")
    (tests / "probe.sh").write_text("")
    (tests / "cfg").mkdir()
    (tests / "cfg" / "local.sh").write_text("")
    (fragments / "test_1.ltsh").write_text(
        _file(
            "# requires:\n#   mdtcount: 2\n#   free_space: 2M\n#   tools: missing_fixture_tool"
        )
    )
    (fragments / "test_2.ltsh").write_text(
        _req("unknown_future_key", "true", "2")
    )
    check = {
        "1": {"mdtcount": "met", "free_space": "met", "tools": "unknown"},
        "2": {"unknown_future_key": "met"},
    }
    script = "\n".join(ltsh_preflight.install(str(tmp_path), check))
    script += """
set -e
export LUSTRE=$1 TESTSUITE=probe LTVM_LTSH_PREFLIGHT_DIR=$1
export LTVM_LTSH_PREFLIGHT="$1/ltsh-preflight.sh"
log() { :; }
is_mounted() { return 0; }
fixture_df() { echo 1024; }
LFS=fixture_df
MDSCOUNT=1
run_test_filtered() { echo "TEST $1"; }
. "$2"
ltsh_init
. cfg/local.sh
run_test_filtered 1
run_test_filtered 2
"""
    begin = time.monotonic()
    run = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "stub",
            str(tmp_path),
            str(lustre_tests / "ltsh.sh"),
        ],
        cwd=tests,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    elapsed = time.monotonic() - begin
    report = (tmp_path / ltsh_preflight.REPORT).read_text()
    assert re.search(
        r"1\tmdtcount\tltvm expected run, Lustre says skip", report
    )
    assert re.search(
        r"1\tfree_space\tltvm expected run, Lustre says skip", report
    )
    assert "2\tunknown_future_key\tnot checked by this tree" in report
    assert "missing_fixture_tool" not in report
    assert run.stdout.index("warning:") < run.stdout.index("TEST 1")
    assert "TEST 2" in run.stdout
    assert elapsed < 3


@pytest.mark.parametrize("rc", [0, 1])
def test_filling_job_reformats_after_the_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: int
) -> None:
    monkeypatch.setattr(suite_run, "run_dir", lambda _: str(tmp_path))
    (tmp_path / "drop-cache.sh").write_text("")
    base = tmp_path / "guest"
    base.mkdir()
    (base / "auster").write_text(
        "setup_if_needed() { echo 'before'; }\n"
        f"formatall() {{ echo 'format'; return {rc}; }}\n"
        "setup_if_needed\n"
        "echo 'body'\n"
        "RC=0\n"
        'echo "Finished at stub"\n'
        'exit "$RC"\n'
    )
    generated = suite_run.run_script(
        "fixture-run", str(base), "fixture", reformat_after=True
    )
    patch = next(
        line for line in generated.splitlines() if line.startswith("sed -E -e")
    )
    subprocess.run(["bash", "-c", patch], cwd=base, check=True, timeout=10)
    result = subprocess.run(
        ["bash", str(tmp_path / "auster")],
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.stdout.splitlines() == [
        "before",
        "body",
        "format",
        "Finished at stub",
    ]
    assert result.returncode == rc
    assert (tmp_path / "reformat-error").exists() == bool(rc)
