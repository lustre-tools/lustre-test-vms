"""suite_nested: subtests that run another suite, cut by the queue."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    queue_ops,
    queue_plan,
    queue_summary,
    suite_run,
    suite_shape,
)
from ltvm_pkg import suite_nested as sn
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
from tests.test_suite_queue import FakeOps, _args, _queue

COMPR = """\
test_sanity()
{
	export sanity_STRIPEPARAMS="$sanity_compr_STRIPEPARAMS"
	bash sanity.sh
}
run_test sanity "Run sanity with PFL layout"

test_sanityn()
{
	export sanityn_STRIPEPARAMS="$sanity_compr_STRIPEPARAMS"
	bash sanityn.sh
	return 0
}
run_test sanityn "Run sanityn with PFL layout"

test_1000() {
	bash oos.sh $MOUNT
}
run_test 1000 "ordinary"

test_fsx() {
	[[ "$ost1_FSTYPE" == "ldiskfs" ]] || skip "need ldiskfs backend"
	fsx_STRIPEPARAMS="-E eof" ONLY=fsx SLOW=yes bash sanity-benchmark.sh
}
run_test fsx "fixed selection"
"""

DOM = """\
test_1() {
	true
}
run_test 1 "ordinary"

test_sanity()
{
	local testlist="2 3a \\
			4"

	# a comment
	(( $MDS1_VERSION >= $(version_code 2.14.52) )) &&
		testlist+=" 5"

	export SANITY_ONLY=${SANITY_ONLY:-$testlist}
	# another
	ONLY_REPEAT=${SANITY_REPEAT:-1} OSC="mdc" DOM="yes" bash sanity.sh ||
		error "sanity-dom failed sanity"
}
run_test sanity "Run sanity with Data-on-MDT files"
"""

DNE = """\
test_sanity()
{
	[ ! -f sanity.sh ] && skip_env "No sanity.sh skipping"
	for index in $(seq $PARALLEL_RUNS); do
		DIR=$ORIGIN_DIR/dir${index} PARALLEL=yes \\
		YAML_LOG="" bash sanity.sh &
	done
}
run_test sanity "Run sanity parallel"
"""


# The same subtests since LU-21643.
COMPR_NEW = """\
test_sanity()
{
	export sanity_STRIPEPARAMS="$sanity_compr_STRIPEPARAMS"
	run_nested_suite sanity.sh ||
		error "sanity-compr failed sanity:" \\
			"$(nested_suite_failures sanity.sh)"
}
run_test sanity "Run sanity with PFL layout"

test_fsx() {
	fsx_STRIPEPARAMS="-E eof -c -1" ONLY=fsx FSX_COUNT=2500 SLOW=yes \\
		run_nested_suite sanity-benchmark.sh ||
		error "sanity-compr failed sanity-benchmark:" \\
			"$(nested_suite_failures sanity-benchmark.sh)"
}
run_test fsx "fixed selection"
"""

DOM_NEW = DOM.replace(
    """DOM="yes" bash sanity.sh ||
		error "sanity-dom failed sanity"
""",
    """DOM="yes" \\
		run_nested_suite sanity.sh ||
		error "sanity-dom failed sanity:" \\
			"$(nested_suite_failures sanity.sh)"
""",
)


def _suite(*names: str) -> str:
    return "".join(
        f'test_{n}() {{\n\ttrue\n}}\nrun_test {n} "x"\n' for n in names
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    tests = tmp_path / "tree" / "lustre" / "tests"
    tests.mkdir(parents=True)
    for name, text in {
        "sanity": _suite("1", "2", "3a", "3b", "4", "5", "51f"),
        "sanityn": _suite("1", "2a"),
        "sanity-benchmark": _suite("dbench", "fsx"),
        "oos": "echo no subtests\n",
        "sanity-compr": COMPR,
        "sanity-dom": DOM,
        "dne_sanity": DNE,
    }.items():
        (tests / f"{name}.sh").write_text(text)
    return tmp_path / "tree"


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _cfg(tree: Path, **kw: Any) -> dict[str, Any]:
    return {
        "lustre_tree": str(tree),
        "shapes": suite_shape.shapes_from_args([], {}),
        "default_shape": "single",
        **kw,
    }


def _plan(
    tree: Path,
    *suites: str,
    cfg: dict[str, Any] | None = None,
    chunk: float = 2400,
    **args: Any,
) -> dict[str, dict[str, Any]]:
    cfg = cfg if cfg is not None else _cfg(tree)
    specs, sel = queue_plan.selections_from_args(
        _args(suites=list(suites), **args), cfg
    )
    jobs = sp.plan(
        queue_plan.fit_shapes(specs, cfg), tree, chunk, selections=sel, ci=None
    )
    return {j.id: j for j in jobs}


class TestFind:
    def test_every_form(self, tree: Path) -> None:
        assert sn.find(tree, "sanity-compr") == [
            sn.Nested("sanity", "sanity"),
            sn.Nested("sanityn", "sanityn"),
        ]
        assert sn.find(tree, "sanity-dom") == [
            sn.Nested("sanity", "sanity", "2 3a 4 5", versioned=True)
        ]
        (dne,) = sn.find(tree, "dne_sanity")
        assert "in the background" in str(dne.problem)
        assert sn.find(tree, "sanity") == []

    def test_run_nested_suite(self, tree: Path) -> None:
        tests = tree / "lustre/tests"
        before = sn.find(tree, "sanity-dom")
        assert DOM_NEW != DOM
        (tests / "sanity-dom.sh").write_text(DOM_NEW)
        assert sn.find(tree, "sanity-dom") == before
        (tests / "sanity-compr.sh").write_text(COMPR_NEW)
        assert sn.find(tree, "sanity-compr") == [sn.Nested("sanity", "sanity")]
        (tests / "sanity-compr.sh").write_text(
            COMPR_NEW.replace("error ", "mystery ", 1)
        )
        assert sn.find(tree, "sanity-compr")[0].problem

    @pytest.mark.parametrize(
        "old, new",
        [
            ("\tbash sanity.sh\n", "\tmystery\n\tbash sanity.sh\n"),
            ("\tbash sanity.sh\n", "\tbash sanity.sh\n\tbash sanity.sh\n"),
            ("\tbash sanity.sh\n", "\tEXCEPT=2 bash sanity.sh\n"),
            ("\tbash sanity.sh\n", "\texport EXCEPT=2\n\tbash sanity.sh\n"),
            ("\tbash sanity.sh\n", "\tbash sanity.sh | tee log\n"),
            ("\tbash sanity.sh\n", "\tif true; then\n\tbash sanity.sh\n\tfi\n"),
        ],
    )
    def test_a_changed_script_is_noticed(
        self, tree: Path, old: str, new: str
    ) -> None:
        script = tree / "lustre/tests/sanity-compr.sh"
        assert old in COMPR
        script.write_text(COMPR.replace(old, new, 1))
        assert sn.find(tree, "sanity-compr")[0].problem


class TestPlan:
    def test_inner_suites_are_cut(self, tree: Path) -> None:
        jobs = _plan(tree, "sanity-compr", "sanity", chunk=40)
        assert jobs["sanity-compr"].only == ["1000", "fsx"]
        inner = [j for k, j in jobs.items() if k.startswith("sanity-compr.s")]
        by: dict[str, list[str]] = {}
        for j in inner:
            by.setdefault(j.outer["subtest"], []).extend(j.tests)
            assert j.outer["suite"] == "sanity-compr"
        assert by == {
            "sanity": ["1", "2", "3a", "3b", "4", "5", "51f"],
            "sanityn": ["1", "2a"],
        }
        assert len(inner) > 2
        # The wrapper's own memory floor went with the suites it ran.
        assert {j.shape for j in jobs.values()} == {"single"}
        assert "outer" not in vars(jobs["sanity.1of2"])

    def test_the_outer_list(self, tree: Path) -> None:
        jobs = _plan(tree, "sanity-dom")
        assert jobs["sanity-dom.sanity"].only == ["2", "3a", "4", "5"]
        # The outer suite takes SANITY_ONLY from the user, and so do we.
        for var in ("SANITY_ONLY", "sanity_ONLY"):
            jobs = _plan(tree, f"sanity-dom:A=b,{var}=51")
            assert jobs["sanity-dom.sanity+A-b" + f"+{var}-51"].only == ["51f"]
            assert jobs["sanity-dom+A-b"].env == ["A=b"]

    def test_selecting_outer_subtests(self, tree: Path) -> None:
        jobs = _plan(tree, "sanity-compr", subtests=["sanity-compr=sanity"])
        assert list(jobs) == ["sanity-compr.sanity"]
        jobs = _plan(
            tree, "sanity-compr", except_subtests=["sanity-compr=sanity"]
        )
        assert set(jobs) == {"sanity-compr", "sanity-compr.sanityn"}
        (job,) = _plan(tree, "sanity-compr:ONLY=1000").values()
        assert job.tests == ["1000"]

    def test_selecting_the_plain_suite_leaves_the_inner_one(
        self, tree: Path
    ) -> None:
        jobs = _plan(tree, "sanity-compr", "sanity", subtests=["sanity=2"])
        assert jobs["sanity"].tests == ["2"]
        assert len(jobs["sanity-compr.sanity"].tests) == 7

    def test_what_stays_whole(self, tree: Path) -> None:
        cfg = _cfg(tree)
        jobs = _plan(tree, "dne_sanity", cfg=cfg)
        assert jobs["dne_sanity+single-mem6144"].nested == "whole"
        assert "background" in cfg["nested_whole"]["dne_sanity sanity"]
        # Servers of another version may get another list.
        cfg = _cfg(tree, interop={"server_tree": "x"})
        jobs = _plan(tree, "sanity-dom", cfg=cfg)
        assert jobs["sanity-dom"].tests == ["1", "sanity"]
        assert "servers' version" in cfg["nested_whole"]["sanity-dom sanity"]

    def test_a_split_uses_the_inner_suites_entry(
        self, tree: Path, tmp_path: Path
    ) -> None:
        f = tmp_path / "split.json"
        f.write_text(
            json.dumps(
                {
                    "sanity-compr": {
                        "single": ["1000", "fsx", "sanity"],
                        "cluster": ["sanityn"],
                    },
                    "sanityn": {"single": ["1"], "cluster": ["2a"]},
                }
            )
        )
        jobs = _plan(
            tree, "sanity-compr", subtests_file=str(f), subtests_key="split"
        )
        assert {k: j.tests for k, j in jobs.items() if "sanityn" in k} == {
            "sanity-compr.sanityn": ["1"],
            "sanity-compr.sanityn+cluster": ["2a"],
        }

    def test_timings_are_its_own(self, tree: Path) -> None:
        store = sp.TimingStore()
        rows = [
            {"name": "test_sanity", "status": "PASS", "duration": "50"},
            {
                "name": "test_1",
                "status": "PASS",
                "duration": "40",
                "within": "test_sanity",
            },
        ]
        store.record("ldiskfs", [{"name": "sanity-compr", "subtests": rows}])
        plain = [
            {"name": f"test_{t}", "status": "PASS", "duration": "7"}
            for t in ("1", "2")
        ]
        store.record("ldiskfs", [{"name": "sanity", "subtests": plain}])
        assert store.durations("ldiskfs", "sanity") == {"1": [7], "2": [7]}
        jobs = _plan(tree, "sanity-compr", "sanity")
        assert jobs["sanity"].weights["1"] == 7
        # Its own time, else the plain suite's.
        weights = jobs["sanity-compr.sanity"].weights
        assert (weights["1"], weights["2"]) == (40, 7)

    def test_must_run_covers_the_inner_subtests(self, tree: Path) -> None:
        cfg = _cfg(tree)
        specs, sel = queue_plan.selections_from_args(
            _args(suites=["sanity-compr"]), cfg
        )
        req = sp.MustRun(
            {"sanity-compr": {"sanity": ["why"]}, "sanity": {"2": ["why"]}}
        )
        sp.plan(specs, tree, 2400, selections=sel, ci=None, must_run=req)
        (found,) = req.record["subtests"]
        assert found["jobs"] == ["sanity-compr.sanity"]
        # The plain sanity is not queued; its namesake does not count.
        (missing,) = req.record["not_planned"]
        assert (missing["suite"], missing["name"]) == ("sanity", "2")


def _script(**kw: Any) -> str:
    return suite_run.run_script(
        "r1", "/usr/lib64/lustre", "sanity", suite_run.RunOptions(**kw)
    )


class TestRun:
    def test_run_script(self) -> None:
        line = _script(
            only="1 2", env=["A=b"], outer=("sanity-compr", "sanity")
        ).splitlines()[-2]
        assert line.startswith(
            "A=b SANITY_COMPR_ONLY=sanity SANITY_ONLY='1 2' bash "
        )
        assert line.endswith("/logs sanity-compr")

    def test_a_whole_nested_run_keeps_only_from_the_inner_suite(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        got: dict[str, Any] = {}
        monkeypatch.setattr(
            suite_run,
            "start",
            lambda t, rid, suite, options: got.update(vars(options)),
        )
        monkeypatch.setattr(queue_ops.Ops, "_t", lambda self, vm: None)
        job = Job(
            id="1", suite="dne_sanity", env=[], only=["sanity"], nested="whole"
        )
        queue_ops.Ops({"vcpus": 2, "mem": 2048}, tmp_path).start(
            "vm", job, "r1"
        )
        assert got["only"] is None
        assert got["env"] == ["DNE_SANITY_ONLY=sanity"]


def _row(name: str, status: str | None) -> str:
    out = f"        -\n            name: test_{name}\n"
    if status:
        out += _end(status)
    return out


def _end(status: str) -> str:
    return f"            status: {status}\n            duration: 3\n"


class NestedOps(FakeOps):
    """A script's results are the inner suite's; "outer" is the outer
    subtest's own status (None: the run ended inside it).  With
    *own_file* the inner suite logs as run_nested_suite makes it."""

    own_file = False

    def collect(self, vm: str, run_id: str, dest: Path, **kw: Any) -> bool:
        _, s = self.runs[run_id]
        text = (
            "Tests:\n-\n        name: sanity-compr\n"
            f"        submission: {run_id}\n        SubTests:\n"
        )
        text += _row("setup", "PASS") + _row("sanity", None)
        inner = _row("setup", "PASS")
        inner += "".join(_row(n, st) for n, st, _ in s.get("results", []))
        if s.get("unfinished"):
            inner += _row(s["unfinished"], None)
        if s.get("outer"):
            inner += _row("cleanup", "PASS")
        logs = dest / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        if self.own_file:
            (logs / "sanity-compr.test_sanity.sanity.yml").write_text(inner)
        else:
            text += inner
        if s.get("outer"):
            text += _end(s["outer"])
        (logs / "results.yml").write_text(text)
        return True


def _run(
    tree: Path,
    tmp_path: Path,
    scripts: list[list[dict[str, Any]]],
    chunk: float = 2400,
) -> tuple[sq.Queue, Job]:
    jobs = list(
        _plan(
            tree, "sanity-compr", subtests=["sanity-compr=sanity"], chunk=chunk
        ).values()
    )
    assert len(jobs) == len(scripts)
    ops = NestedOps({j.id: s for j, s in zip(jobs, scripts)})
    q = _queue(tmp_path, jobs, ops, max_vms=1)
    q.run()
    return q, queue_summary.summarize(tmp_path, q.state)


def _done(tests: str, outer: str = "PASS", bad: str = "") -> dict[str, Any]:
    return {
        "verdict": "done",
        "outer": outer,
        "results": [
            (t, "FAIL" if t in bad.split() else "PASS", 3)
            for t in tests.split()
        ],
    }


def test_read_results(tmp_path: Path) -> None:
    head = "Tests:\n-\n        name: sanity-compr\n        SubTests:\n"
    path = tmp_path / "results.yml"
    path.write_text(
        head
        + _row("setup", "PASS")
        + _row("sanity", "FAIL")
        + _row("sanity", "PASS")
        + _row("fsx", "PASS")
    )
    (tmp_path / "sanity-compr.test_sanity.sanity.yml").write_text(
        _row("1", "PASS") + _row("2", "FAIL")
    )
    (tmp_path / "sanity-dom.test_sanity.sanity.yml").write_text(
        _row("9", "FAIL")
    )
    (suite,) = suite_run.read_results(path)
    assert [
        (t["name"], t["status"], t.get("within")) for t in suite["subtests"]
    ] == [
        ("test_setup", "PASS", None),
        ("test_sanity", "FAIL", None),
        ("test_1", "PASS", "test_sanity"),
        ("test_2", "FAIL", "test_sanity"),
        ("test_sanity", "PASS", None),
        ("test_fsx", "PASS", None),
    ]


@pytest.mark.parametrize("own_file", [False, True], ids=["in one", "own file"])
class TestResults:
    ALL = "1 2 3a 3b 4 5 51f"

    @pytest.fixture(autouse=True)
    def _where(self, own_file: bool, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(NestedOps, "own_file", own_file)

    def test_a_pass(self, tree: Path, tmp_path: Path) -> None:
        _, s = _run(
            tree,
            tmp_path,
            [[_done("1 2 3a 3b")], [_done("4 5 51f")]],
            chunk=40,
        )
        by = dict(zip(s["suite_tags"], s["suites"]))
        assert by["sanity-compr.sanity"]["pass"] == 7
        assert by["sanity-compr"]["pass"] == 1
        assert by["sanity-compr.sanity"]["suite"] == "sanity-compr/sanity"
        (outer,) = s["nested"]
        assert outer["status"] == "PASS" and len(outer["jobs"]) == 2
        assert s["result"] == "pass"
        store = sp.TimingStore()
        assert len(store.durations("ldiskfs", "sanity-compr/sanity")) >= 7
        assert store.durations("ldiskfs", "sanity") == {}
        # One job's share of its time is not the subtest's time.
        assert "sanity" not in store.durations("ldiskfs", "sanity-compr")

    @pytest.mark.parametrize("outer", ["FAIL", "PASS"])
    def test_a_failure_inside_fails_the_outer_subtest(
        self,
        tree: Path,
        tmp_path: Path,
        outer: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _, s = _run(tree, tmp_path, [[_done(self.ALL, outer, bad="2")]])
        assert [
            (f["suite"], f["name"], f["status"]) for f in s["failures"]
        ] == [
            ("sanity-compr/sanity", "test_2", "FAIL"),
            ("sanity-compr", "test_sanity", "FAIL"),
        ]
        assert s["failures"][1]["error"] == "failed inside: 2"
        assert s["result"] == "fail"
        queue_summary.print_summary(s)
        out = capsys.readouterr().out
        assert "FAIL sanity-compr/sanity test_2" in out
        assert "FAIL sanity-compr test_sanity" in out

    def test_the_outer_subtest_may_fail_alone(
        self, tree: Path, tmp_path: Path
    ) -> None:
        _, s = _run(tree, tmp_path, [[_done(self.ALL, "FAIL")]])
        assert [f["suite"] for f in s["failures"]] == ["sanity-compr"]
        assert s["result"] == "fail"

    def test_a_crash_goes_on_after_the_inner_subtest(
        self, tree: Path, tmp_path: Path
    ) -> None:
        crash = {
            "verdict": "crash",
            "results": [("1", "PASS", 3), ("2", "PASS", 3)],
            "unfinished": "3a",
        }
        q, s = _run(tree, tmp_path, [[crash, _done("3b 4 5 51f")]])
        (job,) = q.state["jobs"]
        assert job.attempts[1]["only"] == ["3b", "4", "5", "51f"]
        assert [
            (f["suite"], f["name"], f["status"]) for f in s["failures"]
        ] == [
            ("sanity-compr/sanity", "test_3a", "unfinished"),
            ("sanity-compr", "test_sanity", "FAIL"),
        ]
        by = dict(zip(s["suite_tags"], s["suites"]))
        assert by["sanity-compr.sanity"]["pass"] == 6

    def test_an_outer_pass_with_nothing_inside_is_no_pass(
        self, tree: Path, tmp_path: Path
    ) -> None:
        _, s = _run(tree, tmp_path, [[_done(""), _done("")]])
        assert s["result"] == "fail"
        assert s["nested"][0]["status"] == "FAIL"
        assert s["suites"][0]["not_run"] == 7
