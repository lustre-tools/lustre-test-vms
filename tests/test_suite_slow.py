"""suite_slow: what SLOW=no leaves out, and how a queue plans it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_command, suite_slow
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_shape as ss
from tests.test_suite_plan import _script, _tree

LISTS = """
[ "$SLOW" = "no" ] && EXCEPT_SLOW="7 12"
if [[ "$mds1_FSTYPE" == "zfs" ]]; then
	# comment
	[[ "$SLOW" == "no" ]] && EXCEPT_SLOW="$EXCEPT_SLOW 51b"
fi
if [[ $(hostname) == oleg* ]]; then
	EXCEPT_SLOW+=" 51c"
fi
"""


def test_reads_the_lists_a_backend_uses() -> None:
    assert suite_slow.script_slow(LISTS, "ldiskfs") == ["7", "12"]
    assert suite_slow.script_slow(LISTS, "zfs") == ["7", "12", "51b"]
    block = 'if [ "$SLOW" = "no" ]; then\n\tEXCEPT_SLOW+=" 5,6"\nfi\n'
    assert suite_slow.script_slow(block, "ldiskfs") == ["5", "6"]
    assert suite_slow.script_slow('EXCEPT_SLOW="9"\n', "ldiskfs") == []


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    tree = _tree(
        tmp_path,
        {
            "sanity.sh": LISTS
            + _script(["1", "7a", "7b", "12", "51b", "51c", "90"])
        },
    )
    files = tree / "lustre" / "tests" / "sanity.d"
    files.mkdir()
    (files / "test_90.ltsh").write_text(
        "# ---\n# summary: slow by its header\n# slow: true\n# ...\n"
        "test_90() { :; }\n"
    )
    return tree


def test_groups_and_headers(tree: Path) -> None:
    got = suite_slow.slow_subtests(tree, "sanity", "ldiskfs", {"90"})
    assert got == ["7a", "7b", "12", "90"]


def _queue(
    tree: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[list[dict[str, Any]], str]:
    from tests.test_parser_coverage import ltvm

    argv = ["suite", "queue", "--lustre-tree", str(tree), "--dry-run"]
    argv += ["--no-ci", "--chunk-minutes", "40"]
    args = ltvm.build_parser().parse_args([*argv, "--json", "sanity", *extra])
    assert queue_command.cmd_suite_queue(args) == 0
    out = capsys.readouterr()
    return json.loads(out.out)["jobs"], out.err


def test_left_out_costs_nothing_and_is_named(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    jobs, err = _queue(tree, capsys)
    left = {t for j in jobs for t in j.get("left_out", [])}
    assert left == {"7a", "7b", "12", "90"}
    assert sum(j["sources"].get("left-out", 0) for j in jobs) == 4
    assert "4 slow subtests are left out" in err
    assert "sanity 90" not in err


def test_slow_plans_them_with_time(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ordinary, _ = _queue(tree, capsys)
    jobs, err = _queue(tree, capsys, "--slow")
    assert not any("left_out" in j for j in jobs)
    assert "left out" not in err
    more = sum(j["est"] for j in jobs) - sum(j["est"] for j in ordinary)
    # Scaled as CI times are.
    assert more == pytest.approx(4 * suite_slow.DEFAULT_SECONDS * sp.CI_SCALE)


def test_slow_keys_timings_apart_on_every_shape() -> None:
    cfg = {"slow": True}
    shapes = ss.shapes_from_args([], cfg)
    assert ss.tag(shapes["single"], cfg) == "single:slow=1"
    assert ss.tag(shapes["cluster"], cfg) == "cluster:slow=1"
    assert ss.tag(ss.shapes_from_args([], {})["single"], {}) == ""
