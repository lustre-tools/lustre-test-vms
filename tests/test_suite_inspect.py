"""Offline selection and queue placement for header-only suites."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from ltvm_pkg import (
    ltsh_header,
    queue_command,
    random_order,
    suite_inspect,
    suite_plan,
    suite_shape,
)
from tests.test_ltsh_headers import _file, _req
from tests.test_ltsh_headers import lustre_tests as lustre_tests
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _tree


def test_needs_cli_header_only_and_redundant_table(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _tree(
        tmp_path,
        {
            "mix.sh": "complete_test 0\n",
            "mix.d/test_2.ltsh": _req("mdtcount", "3", "2"),
            "mix.d/test_1.ltsh": _file(
                "# expect: should_fail\n# slow: true", "1"
            ),
            "mix.d/test_11.ltsh": _req("linux_version", "'> 99.0.0'", "11"),
        },
    )
    monkeypatch.setitem(suite_shape.SUBTEST_NEEDS, "mix", {"2": "mdts>=3"})
    ns = ltvm.build_parser().parse_args(
        ["suite", "needs", "--lustre-tree", str(tree), "--json"]
    )
    assert suite_inspect.command(ns) == 1
    rows = json.loads(capsys.readouterr().out)["subtests"]
    assert [r["subtest"] for r in rows] == ["1", "2", "11"]
    assert rows[0]["expect"] == "should_fail"
    assert rows[0]["result"] == "skip"
    assert rows[0]["reasons"] == ["skipping SLOW test"]
    assert rows[1]["shape"]["mdts"] == 3
    assert rows[1]["tables"]["redundant"]
    assert rows[2]["result"] == "cannot place"


def test_header_random_order_preserves_barriers(tmp_path: Path) -> None:
    plain = "# modifies: []\n# observes: []"
    tree = _tree(
        tmp_path,
        {
            "s.sh": "run_test 4 four\n",
            **{
                f"s.d/test_{n}.ltsh": _file(fields, n)
                for n, fields in [
                    ("1", plain),
                    ("2", plain),
                    ("3", "# observes: []"),
                    ("5", plain),
                    ("6", plain),
                    ("7", plain + "\n# end: stopped"),
                ]
            },
        },
    )
    headers, _ = ltsh_header.read(tree, "s")
    names = suite_plan.list_subtests(tree, "s")
    assert names
    for seed in range(4):
        order = random_order.header_order(seed, "s", names, headers)
        assert order[:6] == random_order.order(
            seed, "s", ["1", "2", "3", "4", "5", "6"]
        )
        assert order[-1] == "7"


def test_fills_free_and_base_exception_in_queue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    tree = _tree(
        tmp_path,
        {
            "fileonly.sh": "complete_test 0\n",
            "fileonly.d/test_1.ltsh": _file("# always_except: LU-1234", "1"),
            "fileonly.d/test_1a.ltsh": _file("# expect: must_fail", "1a"),
            "fileonly.d/test_2.ltsh": _file("# fills: [ost]", "2"),
            "fileonly.d/test_3.ltsh": _req("mdt_free_space", "2G", "3"),
            "fileonly.d/test_4.ltsh": _file("# expect: pass", "4"),
        },
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "fileonly",
            "--lustre-tree",
            str(tree),
            "--dry-run",
            "--no-ci",
            "--no-fork",
            "--json",
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    out, err = capsys.readouterr()
    plan = json.loads(out)
    jobs = {t: j for j in plan["jobs"] for t in j["tests"]}
    assert set(jobs) == {"1", "1a", "2", "3", "4"}
    assert jobs["2"]["tests"] == ["2"] and jobs["2"]["reformat"]
    assert not jobs["2"].get("fresh")
    assert not jobs["3"].get("fresh") and not jobs["3"].get("reformat")
    assert plan["config"]["shapes"][jobs["3"]["shape"]]["disk"] == "5120M"
    assert not plan.get("excluded")
    assert "expected skips for 2 subtest" in err
    assert "requirements left to Lustre for 1 subtest" in err


@pytest.mark.parametrize(
    "value,disk",
    [("'<= 300000'", "366M"), ("'< 1K'", ""), ("'< 1T'", ""), ("'>= 1M'", "")],
)
def test_free_space_limit_gives_small_disks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
    disk: str,
) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    tree = _tree(
        tmp_path,
        {
            "fileonly.sh": "complete_test 0\n",
            "fileonly.d/test_1.ltsh": _req("ost_free_space", value, "1"),
        },
    )
    args = ltvm.build_parser().parse_args(
        "suite queue fileonly --dry-run --no-ci --no-fork --json".split()
        + ["--lustre-tree", str(tree)]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    plan = json.loads(capsys.readouterr().out)
    (job,) = plan["jobs"]
    shapes = plan["config"]["shapes"]
    assert shapes[job["shape"]]["disk"] == (disk or shapes["single"]["disk"])


def test_ldiskfs_header_places_counts_in_a_zfs_queue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tree = _tree(
        tmp_path,
        {
            "fileonly.sh": "complete_test 0\n",
            "fileonly.d/test_1.ltsh": _file(
                "# requires:\n#   fstype: ldiskfs\n#   mdtcount: 3",
            ),
        },
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "needs",
            "fileonly",
            "--lustre-tree",
            str(tree),
            "--zfs",
            "--json",
        ]
    )
    assert suite_inspect.command(args) == 0
    row = json.loads(capsys.readouterr().out)["subtests"][0]
    assert row["shape"]["mdts"] == 3
    assert row["facts"]["fstypes"] == {"mds1": "ldiskfs", "ost1": "ldiskfs"}
    assert row["result"] == "run"


@pytest.mark.parametrize("inline", [False, True])
def test_random_hook_uses_framework_order(
    tmp_path: Path, lustre_tests: Path, inline: bool
) -> None:
    plain = "# modifies: []\n# observes: []"
    script = 'run_test 4 "inline"\n' if inline else ""
    tree = _tree(
        tmp_path,
        {
            "s.sh": script,
            **{
                f"s.d/test_{n}.ltsh": _file(fields, n)
                for n, fields in [
                    ("1", plain),
                    ("2", plain),
                    ("3", "# observes: []"),
                    ("5", plain),
                    ("6", plain),
                    ("7", plain + "\n# end: stopped\n# expect: must_fail"),
                ]
            },
        },
    )
    tests = tree / "lustre" / "tests"
    (tests / "ltsh.awk").symlink_to(lustre_tests / "ltsh.awk")
    hook = tmp_path / "hook.sh"
    hook.write_text(random_order.HOOK)
    stub = r"""
export LUSTRE=$1 TESTSUITE=s LTVM_RANDOM_SUITE=s LTVM_RANDOM_SEED=25
log() { :; }
run_test() { printf '%s %s\n' "$1" "${ERROR_TYPE:-pass}"; }
run_test_must_fail() { local ERROR_TYPE=must_fail; run_test "$@"; }
complete_test() { ltsh_run_before; }
. "$2"
ltsh_init
. "$3"
. "$LUSTRE/tests/s.sh"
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
        timeout=15,
    )
    names = suite_plan.list_subtests(tree, "s")
    headers, _ = ltsh_header.read(tree, "s")
    assert names
    actual = [line.split() for line in result.stdout.splitlines()[1:]]
    assert actual == [
        [name, "must_fail" if name == "7" else "pass"]
        for name in random_order.header_order(25, "s", names, headers)
    ]
