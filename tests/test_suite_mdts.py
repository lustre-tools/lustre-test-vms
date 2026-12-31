"""suite_mdts: which subtests need more MDTs, read from the scripts, and
the queue putting only those on a 4-MDT VM."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_command, queue_ops
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.suite_mdts import ltsh_needs, mdt_needs, script_needs
from tests.test_suite_plan import _tree

SCRIPT = """\
test_1() {
	echo no guard
}
run_test 1 "plain"

test_2() {
	[ $MDSCOUNT -lt 2 ] && skip "needs >= 2 MDTs" && return 0
}
run_test 2 "two"

test_3() {
	[ $MDSCOUNT -lt 4 ] && skip "needs >= 4 MDTs" && return 0
}
run_test 3 "four"

test_4() {
	(( $MDSCOUNT >= 3 )) || skip "needs > 2 MDTs"
}
run_test 4 "three"

test_5() {
	(( MDSCOUNT > 1 )) || skip "needs > 1 MDTs"
}
run_test 5 "more than one"

test_6() {
	[[ $MDSCOUNT -ge 2 ]] && skip "Only for single MDT"
}
run_test 6 "one MDT"

test_7() {
	[[ $MDSCOUNT -le 3 ]] &&
		skip "needs >= 4 MDTs"
}
run_test 7 "guard on two lines"

test_8() {
	$LFS mkdir -c $MDSCOUNT $DIR/$tdir
}
run_test 8 "uses MDSCOUNT, no guard"
"""


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


class TestScript:
    def test_guards(self) -> None:
        assert script_needs(SCRIPT) == {
            "2": 2,
            "3": 4,
            "4": 3,
            "5": 2,
            "7": 4,
        }


class TestLtsh:
    def test_one_subtest_at_the_top_level(self) -> None:
        text = (
            "# ---\n# summary: x\n# requires:\n#   mdtcount: 4\n"
            "#   reason: dne\n# ...\n\ntest_9() {\n\ttrue\n}\n"
        )
        assert ltsh_needs(text) == {"9": 4}

    def test_file_defaults_and_overrides(self) -> None:
        text = """\
# ---
# keywords: [dne]
# requires:
#   mdtcount: 2
# subtests:
#   9a: first
#   9b:
#     summary: second
#     requires:
#       mdtcount: 4
#   9c:
#     summary: third
#     requires:
#       mds1_version: 2.17.50
# ...

test_9a() {
	true
}

# ---
# summary: own header
# requires:
#   mdtcount: 3
# ...
test_9d() {
	true
}

test_9b() {
	true
}

test_9c() {
	true
}
"""
        assert ltsh_needs(text) == {"9a": 2, "9b": 4, "9c": 2, "9d": 3}

    def test_no_count(self) -> None:
        text = "# ---\n# summary: x\n# ...\ntest_9() {\n\ttrue\n}\n"
        assert ltsh_needs(text) == {}

    def test_bad_yaml_is_no_need(self) -> None:
        text = "# ---\n# requires: [\n# ...\ntest_9() {\n\ttrue\n}\n"
        assert ltsh_needs(text) == {}


class TestTree:
    def test_script_and_ltsh(self, tmp_path: Path) -> None:
        tree = _tree(
            tmp_path,
            {
                "s.sh": SCRIPT,
                "s.d/test_9.ltsh": (
                    "# ---\n# summary: x\n# requires:\n#   mdtcount: 4\n"
                    "# ...\ntest_9() {\n\ttrue\n}\n"
                ),
            },
        )
        got = mdt_needs(tree, "s")
        assert got["3"] == 4 and got["9"] == 4 and "1" not in got

    def test_a_wrapper_takes_its_suites_needs(self, tmp_path: Path) -> None:
        tree = _tree(
            tmp_path,
            {"s.sh": SCRIPT, "w.sh": '$LUSTRE/tests/s.sh "$@"\n'},
        )
        assert mdt_needs(tree, "w") == mdt_needs(tree, "s")

    def test_no_script(self, tmp_path: Path) -> None:
        assert mdt_needs(_tree(tmp_path, {}), "missing") == {}


class TestShape:
    def test_three_or_four_go_to_four(self) -> None:
        shapes = ss.shapes_from_args([], {})
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=4) == (
            "single-mdts4"
        )
        assert shapes["single-mdts4"]["mdts"] == 4
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=3) == (
            "single-mdts4"
        )

    def test_two_stays_on_the_default(self) -> None:
        shapes = ss.shapes_from_args([], {})
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=2) is None
        assert set(shapes) == {"single", "cluster"}

    def test_more_than_autotest_has_is_left_to_skip(self) -> None:
        shapes = ss.shapes_from_args([], {})
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=1000) is None

    def test_a_shape_with_four_keeps_them(self) -> None:
        shapes = ss.shapes_from_args([], {"mdt_disks": 4})
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=4) is None
        shapes = ss.shapes_from_args([], {}, {"mdt4"})
        assert ss.subtest_shape("x", "1", "mdt4", shapes, mdts=4) is None

    def test_the_preset_is_reused(self) -> None:
        shapes = ss.shapes_from_args([], {}, {"mdt4"})
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=4) == "mdt4"
        assert ss.tag(shapes["mdt4"]) == "single:mdts=4"

    def test_the_table_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(ss.SUBTEST_NEEDS, "x", {"1": "remote"})
        shapes = ss.shapes_from_args([], {})
        assert ss.subtest_shape("x", "1", "single", shapes, mdts=4) == (
            "single-remote"
        )


class TestQueue:
    def _run(self, tmp_path: Path, capsys: Any, *extra: str) -> dict[str, Any]:
        tree = _tree(tmp_path, {"s.sh": SCRIPT})
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "--lustre-tree",
                str(tree),
                "--dry-run",
                "--no-ci",
                "--json",
                *extra,
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        return json.loads(capsys.readouterr().out)

    def test_only_the_four_mdt_subtests_move(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._run(tmp_path, capsys, "s")
        got = [(j["only"], j["shape"], j["placed"]) for j in out["jobs"]]
        assert got == [
            (["1", "2", "5", "6", "8"], "single", False),
            (["3", "4", "7"], "single-mdts4", True),
        ]
        shapes = out["config"]["shapes"]
        assert shapes["single"]["mdts"] == 2
        assert shapes["single-mdts4"]["mdts"] == 4
        # Admitted by its own size, which is the default VM's memory.
        assert shapes["single-mdts4"]["mem"] == shapes["single"]["mem"]
        argv = queue_ops.Ops(out["config"], tmp_path).create_argv(
            "q1", "single-mdts4"
        )
        assert argv[argv.index("--mdt-disks") + 1] == "4"

    def test_a_suite_on_mdt4_runs_whole(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._run(tmp_path, capsys, "s@mdt4")
        assert [(j["shape"], j["placed"]) for j in out["jobs"]] == [
            ("mdt4", False)
        ]

    def test_mdt_disks_four_runs_whole(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._run(tmp_path, capsys, "s", "--mdt-disks", "4")
        assert [j["shape"] for j in out["jobs"]] == ["single"]
