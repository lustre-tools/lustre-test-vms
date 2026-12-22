"""suite_plan: the subtest order a suite runs in, the timing store, the
estimates and the cut into jobs.  Suite scripts are written into a
scratch tree; nothing runs."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_run


def _tree(tmp_path: Path, scripts: dict[str, str]) -> Path:
    tests = tmp_path / "tree" / "lustre" / "tests"
    tests.mkdir(parents=True)
    for name, text in scripts.items():
        path = tests / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path / "tree"


def _script(names: list[str]) -> str:
    return "".join(f'run_test {n} "subtest {n}"\n' for n in names)


def results_yml(suite: str, rows: list[tuple[str, str, int]], when: str) -> str:
    """A results.yml as auster writes it, in the indentation parse_results
    reads."""
    out = [
        "Tests:",
        "-",
        f"        name: {suite}",
        f"        submission: {when}",
        "        SubTests:",
    ]
    for name, status, dur in rows:
        out += [
            "        -",
            f"            name: test_{name}",
            f"            status: {status}",
            f"            duration: {dur}",
        ]
    return "\n".join(out) + "\n"


class TestSpecs:
    def test_environment_and_tag(self) -> None:
        s = sp.parse_spec("sanity-sec:SHARED_KEY=true,A=b c")
        assert s.suite == "sanity-sec"
        assert s.env == ["SHARED_KEY=true", "A=b c"]
        assert s.tag == "sanity-sec+SHARED_KEY-true+A-b-c"
        assert suite_run._NAME_RE.match(s.tag)

    def test_plain_suite(self) -> None:
        assert sp.parse_spec("sanity") == sp.SuiteSpec("sanity", [])
        assert sp.parse_spec("sanity").tag == "sanity"

    @pytest.mark.parametrize("bad", ["", "-x", "sanity:NOVALUE", "a b"])
    def test_refused(self, bad: str) -> None:
        with pytest.raises(sp.PlanError):
            sp.parse_spec(bad)


class TestSubtestList:
    def test_script_order_and_variants(self, tmp_path: Path) -> None:
        tree = _tree(
            tmp_path,
            {
                "sanity.sh": "run_test 2 x\n  run_test 1 y\n"
                "run_test_must_fail 3a z\nrun_test 2 again\n"
                "# run_test 9 commented\n"
            },
        )
        assert sp.list_subtests(tree, "sanity") == ["2", "1", "3a"]

    def test_script_without_extension(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path, {"racer": _script(["1"])})
        assert sp.list_subtests(tree, "racer") == ["1"]

    def test_a_variable_name_means_run_whole(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path, {"pjd.sh": "run_test 1 x\nrun_test $t y\n"})
        assert sp.list_subtests(tree, "pjd") is None

    def test_missing(self, tmp_path: Path) -> None:
        assert sp.list_subtests(_tree(tmp_path, {}), "nope") is None

    def test_a_wrapper_lists_the_suite_it_runs(self, tmp_path: Path) -> None:
        """parallel-scale-nfsv3.sh runs parallel-scale-nfs.sh."""
        tree = _tree(
            tmp_path,
            {
                "nfs.sh": _script(["1", "2"]),
                "nfsv3.sh": ". $LUSTRE/tests/test-framework.sh\n"
                "${LUSTRE}/tests/nfs.sh 3\n",
                "loop.sh": "$LUSTRE/tests/loop.sh\n",
                "gone.sh": "$LUSTRE/tests/none.sh\n",
            },
        )
        assert sp.list_subtests(tree, "nfsv3") == ["1", "2"]
        assert sp.list_subtests(tree, "loop") is None
        assert sp.list_subtests(tree, "gone") is None

    def test_ltsh_files_merge_as_ltsh_sh_does(self, tmp_path: Path) -> None:
        tree = _tree(
            tmp_path,
            {
                "sanity.sh": _script(["1", "230h", "230j", "300", "x"]),
                "sanity.d/test_230i.ltsh": "# ---\ntest_230i() {\n}\n"
                "test_230A() {\n}\n",
                "sanity.d/test_5.ltsh": "test_5() {\n\ttrue\n}\n",
                "sanity.d/test_999.ltsh": "test_999() {\n}\n",
            },
        )
        assert sp.list_subtests(tree, "sanity") == [
            "1",
            "5",
            "230h",
            "230i",
            "230j",
            "230A",
            "300",
            "x",
            "999",
        ]

    def test_sort_key_inverts_case(self) -> None:
        keys = sorted(["27I", "27a", "27aa", "27b", "3", "x"], key=sp.sort_key)
        assert keys == ["3", "27a", "27aa", "27b", "27I", "x"]

    def test_groups_keep_a_bare_number_with_its_letters(self) -> None:
        assert sp.groups(["55", "56", "56a", "56b", "57", "x", "y"]) == [
            ["55"],
            ["56", "56a", "56b"],
            ["57"],
            ["x"],
            ["y"],
        ]

    def test_letters_without_a_bare_number_stand_alone(self) -> None:
        assert sp.groups(["55", "56a", "56b", "56aa", "57"]) == [
            ["55"],
            ["56a"],
            ["56b"],
            ["56aa"],
            ["57"],
        ]


class TestSelection:
    tests = ["0a", "0b", "1", "2a", "2b", "3"]

    def test_names_and_ranges_in_run_order(self) -> None:
        assert sp.select(self.tests, ["3", "0b..1", "test_0a"], "s") == [
            "0a",
            "0b",
            "1",
            "3",
        ]
        assert sp.select(self.tests, ["..0b"], "s") == ["0a", "0b"]
        assert sp.select(self.tests, ["2b.."], "s") == ["2b", "3"]

    def test_strict_refuses_unknown(self) -> None:
        with pytest.raises(sp.PlanError, match="no subtest '9'"):
            sp.select(self.tests, ["9"], "s")
        assert sp.select(self.tests, ["9", "1"], "s", strict=False) == ["1"]

    def test_backwards_range(self) -> None:
        with pytest.raises(sp.PlanError, match="backwards"):
            sp.select(self.tests, ["3..1"], "s")

    def test_except(self) -> None:
        sel = sp.Selection(None, ["1", "2a..2b"])
        assert sp.resolve(self.tests, sel, "s") == (["0a", "0b", "3"], [])

    def test_only_less_except(self) -> None:
        sel = sp.Selection(["0a..2b"], ["1"])
        assert sp.resolve(self.tests, sel, "s") == (
            ["0a", "0b", "2a", "2b"],
            [],
        )

    def test_unknown_order(self) -> None:
        assert sp.resolve(None, sp.Selection(None, ["5"]), "s") == (None, ["5"])
        assert sp.resolve(None, sp.Selection(["2", "1"]), "s") == (
            ["2", "1"],
            [],
        )
        with pytest.raises(sp.PlanError, match="range"):
            sp.resolve(None, sp.Selection(["1..2"]), "s")

    def test_parse_limits(self) -> None:
        assert sp.parse_limits(["sanity=1, 2a..3", "sanity=9"]) == {
            "sanity": ["1", "2a..3", "9"]
        }
        with pytest.raises(sp.PlanError):
            sp.parse_limits(["sanity"])
        with pytest.raises(sp.PlanError):
            sp.parse_limits(["sanity="])

    def test_file_with_key(self, tmp_path: Path) -> None:
        f = tmp_path / "sel.json"
        f.write_text(
            json.dumps(
                {
                    "sanity": {"cluster": ["test_1", "2a"], "single": []},
                    "sanityn": {"single": ["3"]},
                }
            )
        )
        sel = sp.load_selection_file(f, "cluster")
        assert sel["sanity"].only == ["1", "2a"]
        assert sel["sanityn"].only == []
        assert not sel["sanity"].strict
        inv = sp.load_selection_file(f, "cluster", invert=True)
        assert inv["sanity"].only is None
        assert inv["sanity"].exclude == ["1", "2a"]

    def test_file_plain_lists(self, tmp_path: Path) -> None:
        f = tmp_path / "sel.json"
        f.write_text(json.dumps({"sanity": ["1", "2"]}))
        assert sp.load_selection_file(f)["sanity"].only == ["1", "2"]

    @pytest.mark.parametrize(
        "body", ["[]", '{"sanity": 3}', '{"sanity": {"x": [1]}}', "nope"]
    )
    def test_bad_files(self, tmp_path: Path, body: str) -> None:
        f = tmp_path / "sel.json"
        f.write_text(body)
        with pytest.raises(sp.PlanError):
            sp.load_selection_file(f, "x" if "x" in body else None)


class TestTimingStore:
    def _suites(
        self, rows: list[tuple[str, str, int]], when: str = "t1"
    ) -> Any:
        return suite_run.parse_results(results_yml("sanity", rows, when))

    def test_records_and_keeps_the_last_few(self, tmp_path: Path) -> None:
        store = sp.TimingStore(tmp_path / "t.json")
        for i in range(sp.KEEP + 2):
            store.record("ldiskfs", self._suites([("1", "PASS", i)], f"t{i}"))
        d = store.durations("ldiskfs", "sanity")
        assert d["1"] == list(range(2, sp.KEEP + 2))
        assert store.durations("zfs", "sanity") == {}

    def test_a_run_read_twice_counts_once(self, tmp_path: Path) -> None:
        store = sp.TimingStore(tmp_path / "t.json")
        rows = [("1", "PASS", 5), ("2", "SKIP", 0), ("3", "", 9)]
        assert store.record("ldiskfs", self._suites(rows)) == 1
        assert store.record("ldiskfs", self._suites(rows)) == 0
        assert store.durations("ldiskfs", "sanity") == {"1": [5]}

    def test_skips_are_not_recorded(self, tmp_path: Path) -> None:
        store = sp.TimingStore(tmp_path / "t.json")
        rows = [("1", "PASS", 0), ("2", "SKIP", 0), ("3", "FAIL", 4)]
        assert store.record("ldiskfs", self._suites(rows)) == 2
        assert store.durations("ldiskfs", "sanity") == {"1": [0], "3": [4]}
        assert json.loads(store.path.read_text())["version"] == 2

    def test_skips_only_add_nothing(self, tmp_path: Path) -> None:
        store = sp.TimingStore(tmp_path / "t.json")
        assert store.record("ldiskfs", self._suites([("2", "SKIP", 0)])) == 0
        assert store.durations("ldiskfs", "sanity") == {}

    def test_version_1_zeros_are_dropped(self, tmp_path: Path) -> None:
        f = tmp_path / "t.json"
        f.write_text(
            json.dumps(
                {
                    "version": 1,
                    "seen": ["k"],
                    "fstypes": {
                        "ldiskfs": {"sanity": {"1": [0, 0], "2": [0, 9, 0]}}
                    },
                }
            )
        )
        store = sp.TimingStore(f)
        assert store.durations("ldiskfs", "sanity") == {"2": [9]}
        store.record("ldiskfs", self._suites([("3", "PASS", 0)]))
        d = json.loads(f.read_text())
        assert d["version"] == 2
        assert d["seen"][0] == "k"
        # a version 2 file keeps a pass's 0
        assert store.durations("ldiskfs", "sanity") == {"2": [9], "3": [0]}

    def test_writers_in_threads_lose_nothing(self, tmp_path: Path) -> None:
        store = sp.TimingStore(tmp_path / "t.json")

        def add(i: int) -> None:
            sp.TimingStore(store.path).record(
                "ldiskfs", self._suites([(str(i), "PASS", i)], f"w{i}")
            )

        threads = [threading.Thread(target=add, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(store.durations("ldiskfs", "sanity")) == 8

    def test_default_path_is_under_state(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("LTVM_SUITE_TIMINGS", raising=False)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        assert sp.timings_path() == tmp_path / "ltvm" / "suite-timings.json"
        monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "x.json"))
        assert sp.timings_path() == tmp_path / "x.json"

    def test_corrupt_file_reads_empty(self, tmp_path: Path) -> None:
        (tmp_path / "t.json").write_text("{nope")
        assert (
            sp.TimingStore(tmp_path / "t.json").durations("ldiskfs", "s") == {}
        )

    def test_learn_reads_the_runs_fstype(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "t.json"))
        dest = tmp_path / "run"
        (dest / "logs" / "x").mkdir(parents=True)
        (dest / "logs" / "x" / "results.yml").write_text(
            results_yml("sanity", [("1", "PASS", 7)], "t")
        )
        (dest / "fstype").write_text("zfs\n")
        assert suite_run.learn(dest) == 1
        assert sp.TimingStore().durations("zfs", "sanity") == {"1": [7]}


class TestEstimate:
    def test_local_then_ci_then_default(self) -> None:
        secs, src = sp.estimate(
            ["1", "2", "3"], {"1": [10, 30, 20], "2": [7]}, {"1": 100.0}
        )
        assert secs == {
            "1": 20.0,
            "2": 7.0,
            "3": sp.DEFAULT_SUBTEST_SECONDS,
        }
        assert src == {"1": "local", "2": "local", "3": "default"}

    def test_scale_learned_from_the_suite(self) -> None:
        local = {str(i): [10] for i in range(5)}
        ci = {str(i): 40.0 for i in range(6)}
        secs, _ = sp.estimate(["5"], local, ci)
        assert secs["5"] == pytest.approx(10.0)


class TestSplit:
    def test_even_contiguous_pieces(self) -> None:
        tests = [str(i) for i in range(10)]
        secs = {t: 60.0 for t in tests}
        pieces = sp.split(sp.groups(tests), secs, 240)
        assert len(pieces) == 3
        assert [t for p in pieces for t in p] == tests
        assert sorted(len(p) for p in pieces) == [3, 3, 4]

    def test_a_group_with_its_bare_number_is_never_cut(self) -> None:
        tests = ["1", "2", "2a", "2b", "3"]
        secs = {t: 100.0 for t in tests}
        pieces = sp.split(sp.groups(tests), secs, 200)
        assert all(
            set(p) >= {"2", "2a", "2b"} or not set(p) & {"2", "2a", "2b"}
            for p in pieces
        )

    def test_lettered_subtests_split_across_jobs(self) -> None:
        tests = ["32a", "32b", "32c", "32d"]
        secs = {t: 600.0 for t in tests}
        pieces = sp.split(sp.groups(tests), secs, 1200)
        assert pieces == [["32a", "32b"], ["32c", "32d"]]

    def test_short_suite_is_one_piece(self) -> None:
        assert sp.split([["1"], ["2"]], {"1": 5.0, "2": 5.0}, 600) == [
            ["1", "2"]
        ]


class TestPlan:
    def _store(self, tmp_path: Path, durs: dict[str, int]) -> sp.TimingStore:
        store = sp.TimingStore(tmp_path / "t.json")
        rows = [(n, "PASS", d) for n, d in durs.items()]
        store.record(
            "ldiskfs", suite_run.parse_results(results_yml("sanity", rows, "x"))
        )
        return store

    def test_chunks_by_local_time_in_order(self, tmp_path: Path) -> None:
        names = [str(i) for i in range(1, 13)]
        tree = _tree(
            tmp_path, {"sanity.sh": _script(names), "pfl.sh": _script(["1"])}
        )
        store = self._store(tmp_path, {n: 100 for n in names})
        jobs = sp.plan(
            [sp.SuiteSpec("sanity"), sp.SuiteSpec("pfl")],
            tree,
            400,
            store=store,
            ci=None,
        )
        ids = [j["id"] for j in jobs]
        assert ids == ["sanity.1of3", "sanity.2of3", "sanity.3of3", "pfl"]
        assert [t for j in jobs[:3] for t in j["only"]] == names
        # The suite's first job mounts; the next two run on its mount.
        assert jobs[0]["est"] == 400 + sp.MOUNT_JOB_SECONDS
        assert [j["setup"] for j in jobs] == [
            sp.MOUNT_JOB_SECONDS,
            sp.KEPT_MOUNT_JOB_SECONDS,
            sp.KEPT_MOUNT_JOB_SECONDS,
            sp.MOUNT_JOB_SECONDS,
        ]
        assert jobs[1]["est"] == 400 + sp.KEPT_MOUNT_JOB_SECONDS
        assert jobs[0]["sources"] == {"local": 4}
        # A suite run whole passes no --only, so nothing the parse
        # missed is left out.
        assert jobs[3]["only"] is None and jobs[3]["tests"] == ["1"]
        assert jobs[3]["kind"] == "single"

    def test_subtests_kept_apart_run_once_each_and_in_order(
        self, tmp_path: Path
    ) -> None:
        names = ["1", "2", "3", "3a", "3b", "4", "5", "6"]
        tree = _tree(tmp_path, {"sanity.sh": _script(names)})
        store = self._store(tmp_path, {n: 100 for n in names})
        asked = []

        def apart(spec: sp.SuiteSpec, env: list[str], tests: list[str]) -> Any:
            asked.append((spec.shape, tests))
            return {"3a", "6"}

        jobs = sp.plan(
            [sp.SuiteSpec("sanity")],
            tree,
            10000,
            store=store,
            ci=None,
            apart=apart,
        )
        # 3 names 3a and 3b too, so the three stay together.
        assert [j["only"] for j in jobs] == [
            ["1", "2", "4", "5"],
            ["3", "3a", "3b", "6"],
        ]
        assert [j["id"] for j in jobs] == ["sanity.1of2", "sanity.2of2"]
        assert asked == [("single", names)]
        # A large part is still cut by length.
        jobs = sp.plan(
            [sp.SuiteSpec("sanity")],
            tree,
            200,
            store=store,
            ci=None,
            apart=apart,
        )
        assert [j["only"] for j in jobs] == [
            ["1", "2"],
            ["4", "5"],
            ["3", "3a", "3b"],
            ["6"],
        ]

    @pytest.mark.parametrize("held", [set(), {"1"}, {"1", "2"}])
    def test_no_job_is_added_for_little_or_nothing(
        self, tmp_path: Path, held: set[str]
    ) -> None:
        tree = _tree(tmp_path, {"sanity.sh": _script(["1", "2"])})
        plans = [
            sp.plan(
                [sp.SuiteSpec("sanity")],
                tree,
                400,
                store=self._store(tmp_path, {"1": 30, "2": 30}),
                ci=None,
                apart=apart,
            )
            for apart in (None, lambda *a: held)
        ]
        assert plans[0] == plans[1]

    def test_every_job_mounts_where_mounts_are_not_kept(
        self, tmp_path: Path
    ) -> None:
        names = [str(i) for i in range(1, 7)]
        tree = _tree(tmp_path, {"sanity.sh": _script(names)})
        store = self._store(tmp_path, {n: 100 for n in names})
        jobs = sp.plan(
            [sp.SuiteSpec("sanity")],
            tree,
            200,
            store=store,
            ci=None,
            keeps_mount=lambda shape: False,
        )
        assert len(jobs) == 3
        assert {j["setup"] for j in jobs} == {sp.MOUNT_JOB_SECONDS}

    def test_local_comes_first_and_ci_is_asked_once(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"sanity.sh": _script(["1", "2", "3"])})
        asked: list[str] = []

        def ci(suite: str) -> dict[str, float]:
            asked.append(suite)
            return {"2": 60.0}

        store = self._store(tmp_path, {"1": 5, "2": 5})
        jobs = sp.plan([sp.SuiteSpec("sanity")], tree, 600, store=store, ci=ci)
        assert asked == ["sanity"]
        assert jobs[0]["weights"] == {
            "1": 5.0,
            "2": 5.0,
            "3": sp.DEFAULT_SUBTEST_SECONDS,
        }
        assert jobs[0]["sources"] == {"local": 2, "default": 1}

    def test_wall_clock_factor_changes_slice_lengths(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"sanity.sh": _script(["1", "2", "3", "4"])})
        specs = [sp.SuiteSpec("sanity")]

        def ci(suite: str) -> dict[str, float]:
            return dict.fromkeys(["1", "2", "3", "4"], 120.0)

        ordinary = sp.plan(specs, tree, 90, ci=ci)
        warp = sp.plan(
            specs, tree, 90, ci=ci, wall_factor=lambda suite, shape: 0.5
        )
        assert len(ordinary) == 3
        assert len(warp) == 2
        assert sum(sum(j["weights"].values()) for j in warp) == 120

    def test_selection_keeps_order_and_passes_only(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"sanity.sh": _script(["1", "2", "3", "4"])})
        store = sp.TimingStore(tmp_path / "t.json")
        jobs = sp.plan(
            [sp.SuiteSpec("sanity")],
            tree,
            3600,
            store=store,
            ci=None,
            selections={"sanity": sp.Selection(["4", "1..2"])},
        )
        assert [j["only"] for j in jobs] == [["1", "2", "4"]]

    def test_selection_leaving_nothing_makes_no_job(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
        jobs = sp.plan(
            [sp.SuiteSpec("sanity")],
            tree,
            600,
            store=sp.TimingStore(tmp_path / "t.json"),
            ci=None,
            selections={"sanity": sp.Selection([], strict=False)},
        )
        assert jobs == []

    def test_except_without_an_order_goes_to_except(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"pjd.sh": "run_test $x y\n"})
        jobs = sp.plan(
            [sp.SuiteSpec("pjd", ["A=1"])],
            tree,
            600,
            store=sp.TimingStore(tmp_path / "t.json"),
            ci=None,
            selections={"pjd": sp.Selection(None, ["7"])},
        )
        assert len(jobs) == 1
        assert jobs[0]["only"] is None and jobs[0]["tests"] is None
        assert jobs[0]["env"] == ["A=1", "EXCEPT=7"]

    def test_missing_script_and_duplicates(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path, {"sanity.sh": _script(["1"])})
        store = sp.TimingStore(tmp_path / "t.json")
        with pytest.raises(sp.PlanError, match="no nope.sh"):
            sp.plan([sp.SuiteSpec("nope")], tree, 600, store=store, ci=None)
        with pytest.raises(sp.PlanError, match="twice"):
            sp.plan(
                [sp.SuiteSpec("sanity"), sp.SuiteSpec("sanity")],
                tree,
                600,
                store=store,
                ci=None,
            )

    def test_deal_order_is_longest_first(self) -> None:
        jobs = [
            {"id": "a", "est": 10},
            {"id": "b", "est": 30},
            {"id": "c", "est": 30},
        ]
        assert [j["id"] for j in sp.deal_order(jobs)] == ["b", "c", "a"]


def test_ci_means_reads_the_bundled_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    f = tmp_path / "ci.json"
    f.write_text(json.dumps({"suites": {"sanity": {"0a": 1.5, "51f": 90}}}))
    monkeypatch.setattr(sp, "CI_TIMINGS", f)
    monkeypatch.setattr(sp, "_ci_cache", None)
    assert sp.ci_means("sanity") == {"0a": 1.5, "51f": 90.0}
    assert sp.ci_means("sanityn") == {}


def test_bundled_ci_timings_load() -> None:
    data = json.loads(sp.CI_TIMINGS.read_text())
    assert "0a" in data["suites"]["sanity"]


def test_the_planner_asks_no_ci_service() -> None:
    src = Path(sp.__file__).read_text()
    assert "subprocess" not in src
    assert "rainshadow" not in src.lower()


class TestReviewFixesPlan:
    def _plan(self, tmp_path: Path, names: list[str], **kw: Any) -> list[Any]:
        tree = _tree(tmp_path, {"sanity.sh": _script(names)})
        return sp.plan(
            kw.pop("specs", [sp.SuiteSpec("sanity", [])]),
            tree,
            600,
            store=sp.TimingStore(tmp_path / "t.json"),
            ci=None,
            **kw,
        )

    def test_a_group_number_names_its_subtests(self, tmp_path: Path) -> None:
        jobs = self._plan(
            tmp_path,
            ["55", "56a", "56b", "57"],
            selections={"sanity": sp.Selection(["56"])},
        )
        assert jobs[0]["only"] == ["56a", "56b"]

    def test_excluding_a_sibling_of_a_bare_number(self, tmp_path: Path) -> None:
        jobs = self._plan(
            tmp_path,
            ["184", "185", "185a", "186"],
            selections={"sanity": sp.Selection(None, ["185a"])},
        )
        assert jobs[0]["only"] == ["184", "185", "186"]
        assert jobs[0]["except"] == ["185a"]

    def test_spec_selection_variables_select(self, tmp_path: Path) -> None:
        jobs = self._plan(
            tmp_path,
            ["1", "2", "3", "4", "5"],
            specs=[
                sp.SuiteSpec(
                    "sanity", ["A=1", "START_AT=2", "STOP_AT=4", "EXCEPT=3"]
                )
            ],
        )
        assert jobs[0]["only"] == ["2", "4"]
        assert jobs[0]["env"] == ["A=1"]

    def test_command_line_stays_strict_with_a_file(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(sp.PlanError, match="no subtest"):
            self._plan(
                tmp_path,
                ["1", "2", "3"],
                selections={
                    "sanity": [
                        sp.Selection(["1", "9"], [], strict=False),
                        sp.Selection(None, ["typo"]),
                    ]
                },
            )

    def test_a_strict_exclude_outside_a_files_list(
        self, tmp_path: Path
    ) -> None:
        jobs = self._plan(
            tmp_path,
            ["1", "2", "3"],
            selections={
                "sanity": [
                    sp.Selection(["1", "2"], [], strict=False),
                    sp.Selection(None, ["3"]),
                ]
            },
        )
        assert jobs[0]["only"] == ["1", "2"]


def test_bundled_cluster_subsets_split() -> None:
    data = json.loads((sp.SUITE_DATA / "cluster-subsets.json").read_text())
    assert data["recovery-small"]["single"]
    assert "cluster" in data["recovery-small"]


class TestDial:
    """--dial: subtests kept by catches per GB-hour, up to a budget."""

    def _plan(
        self,
        tmp_path: Path,
        scripts: dict[str, list[str]],
        durs: dict[str, dict[str, int]],
        dial: sp.Dial | None,
        specs: list[sp.SuiteSpec] | None = None,
    ) -> list[dict[str, Any]]:
        tree = _tree(
            tmp_path,
            {
                f"{name}.sh": names
                if isinstance(names, str)
                else _script(names)
                for name, names in scripts.items()
            },
        )
        store = sp.TimingStore(tmp_path / "t.json")
        for suite, d in durs.items():
            rows = [(n, "PASS", s) for n, s in d.items()]
            store.record(
                "ldiskfs",
                suite_run.parse_results(results_yml(suite, rows, "x")),
            )
        return sp.plan(
            specs or [sp.SuiteSpec(s) for s in scripts],
            tree,
            100 * 3600,
            store=store,
            ci=None,
            dial=dial,
        )

    @staticmethod
    def _dial(
        pct: int, values: dict[str, dict[str, float]], **kw: Any
    ) -> sp.Dial:
        return sp.Dial(pct, values, kw.pop("gb", {"single": 1.0}), **kw)

    def test_budget_fills_best_first_and_skips_what_does_not_fit(
        self, tmp_path: Path
    ) -> None:
        # GB-hours 1, 3, 1, 1; value per GB-hour 10, 3, 2, 0.1.  Half of
        # 6 is 3: 1 fits, 2 does not, and 3 and 4 still do.
        dial = self._dial(
            50, {"sanity": {"1": 10.0, "2": 9.0, "3": 2.0, "4": 0.1}}
        )
        jobs = self._plan(
            tmp_path,
            {"sanity": ["1", "2", "3", "4"]},
            {"sanity": {"1": 3600, "2": 3 * 3600, "3": 3600, "4": 3600}},
            dial,
        )
        assert [j["only"] for j in jobs] == [["1", "3", "4"]]
        r = dial.record
        assert r["left_out_by"] == {"sanity": ["2"]}
        assert (r["subtests"], r["kept"], r["left_out"]) == (4, 3, 1)
        assert r["gb_hours"] == 6 and r["gb_hours_kept"] == 3
        assert r["catch_share_kept"] == round(12.1 / 21.1, 4)

    def test_table_rows_rank_then_always_run(self, tmp_path: Path) -> None:
        dial = self._dial(
            50,
            {"sanity": {"1": 10.0, "2": 9.0, "3": 2.0, "4": 0.1}},
            rotate=2,
            key="k",
        )
        self._plan(
            tmp_path,
            {"sanity": ["1", "2", "3", "4", "5"], "pjd": "run_test $x y\n"},
            {"sanity": {"1": 3600, "2": 3 * 3600, "3": 3600, "4": 3600}},
            dial,
        )
        rows = dial.rows
        assert all(list(r) == list(sp.DIAL_TABLE_COLUMNS) for r in rows)
        assert [(r["subtest"], r["rank"]) for r in rows] == [
            ("1", 1),
            ("2", 2),
            ("3", 3),
            ("4", 4),
            ("5", None),
            (None, None),
        ]
        two = (
            sp.ROTATED_IN
            if sp.rotated_in("k", "sanity", "2", 2)
            else (sp.LEFT_OUT)
        )
        assert [r["decision"] for r in rows] == [
            sp.KEPT,
            two,
            sp.KEPT,
            sp.KEPT,
            sp.NO_VALUE,
            sp.WHOLE_SUITE,
        ]
        first = rows[0]
        assert first["est_s"] == 3600 and first["est_source"] == "local"
        assert first["shape_gb"] == 1.0 and first["cost_gb_h"] == 1.0
        assert first["value_per_10k_runs"] == 1e5
        assert first["value_per_gb_h"] == 10.0
        assert first["cum_gb_share"] == round(1 / 6, 6)
        assert rows[1]["cum_gb_share"] == round(4 / 6, 6)
        assert rows[3]["cum_gb_share"] == 1.0
        assert rows[3]["cum_catch_share"] == 1.0
        assert rows[4]["value"] is None and rows[4]["cost_gb_h"] is not None
        assert rows[5]["job_tag"] == "pjd" and rows[5]["est_source"] == "whole"

    def test_curve_shows_each_budget(self, tmp_path: Path) -> None:
        dial = self._dial(
            50, {"sanity": {"1": 10.0, "2": 9.0, "3": 2.0, "4": 0.1}}
        )
        self._plan(
            tmp_path,
            {"sanity": ["1", "2", "3", "4"]},
            {"sanity": {"1": 3600, "2": 3 * 3600, "3": 3600, "4": 3600}},
            dial,
        )
        curve = {c["pct"]: c for c in dial.record["curve"]}
        assert sorted(curve) == list(sp.CURVE)
        # The same budget as the dial gives the same shares.
        assert curve[50]["gb_share"] == dial.record["gb_share_kept"]
        assert curve[50]["catch_share"] == dial.record["catch_share_kept"]
        # 20% of 6 GB-h takes subtest 1 only.
        assert curve[20] == {
            "pct": 20,
            "gb_share": round(1 / 6, 4),
            "catch_share": round(10 / 21.1, 4),
        }
        assert curve[100]["gb_share"] == curve[100]["catch_share"] == 1.0

    def test_cost_is_the_shapes_memory(self, tmp_path: Path) -> None:
        # The same subtest at the same speed and value: the cluster's
        # copy costs 8 GB-h against 3, so half the budget keeps only the
        # single VM's.
        specs = [
            sp.SuiteSpec("sanity", extra=[sp.Selection(["1"])]),
            sp.SuiteSpec(
                "sanity", [], "cluster", "cluster", [sp.Selection(["2"])]
            ),
        ]
        dial = self._dial(
            50,
            {"sanity": {"1": 1.0, "2": 1.0}},
            gb={"single": 3.0, "cluster": 8.0},
        )
        jobs = self._plan(
            tmp_path,
            {"sanity": ["1", "2"]},
            {"sanity": {"1": 3600, "2": 3600}},
            dial,
            specs,
        )
        assert [j["id"] for j in jobs] == ["sanity"]
        assert dial.record["left_out_by"] == {"sanity+cluster": ["2"]}
        assert dial.record["gb_hours"] == 11

    def test_no_data_always_runs(self, tmp_path: Path) -> None:
        dial = self._dial(1, {"sanity": {"1": 1.0}})
        jobs = self._plan(
            tmp_path,
            {
                "sanity": ["1", "2"],
                "pfl": ["1", "2"],
                "pjd": "run_test $x y\n",
            },
            {"sanity": {"1": 60, "2": 60}},
            dial,
        )
        got = {j["id"]: (j["tests"], j["only"]) for j in jobs}
        # 2 is newer than the data, pfl has none, pjd runs whole.
        assert got == {
            "sanity": (["2"], ["2"]),
            "pfl": (["1", "2"], None),
            "pjd": (None, None),
        }
        assert dial.record["always_run"] == {
            "no_value": 1,
            "no_suite": 2,
            "whole_suite_jobs": 1,
        }
        assert dial.record["left_out_by"] == {"sanity": ["1"]}

    def test_a_spec_left_with_nothing_gets_no_job(self, tmp_path: Path) -> None:
        dial = self._dial(50, {"sanity": {"1": 9.0}, "pfl": {"1": 0.0}})
        jobs = self._plan(
            tmp_path,
            {"sanity": ["1"], "pfl": ["1"]},
            {"sanity": {"1": 60}, "pfl": {"1": 60}},
            dial,
        )
        assert [j["id"] for j in jobs] == ["sanity"]

    def test_100_keeps_everything_as_if_off(self, tmp_path: Path) -> None:
        scripts = {"sanity": ["1", "2", "3"], "pfl": ["1"]}
        durs = {"sanity": {"1": 60, "2": 6000, "3": 5}}
        dial = self._dial(100, {"sanity": {"1": 0.0, "2": 1.0, "3": 5.0}})
        on = self._plan(tmp_path / "a", scripts, durs, dial)
        off = self._plan(tmp_path / "b", scripts, durs, None)
        assert on == off
        assert dial.record["left_out"] == 0
        assert dial.record["gb_share_kept"] == 1.0

    def test_a_left_out_sibling_is_excepted(self, tmp_path: Path) -> None:
        names = ["184", "185", "185a", "186"]
        values = {"184": 1.0, "185": 1.0, "185a": 0.001, "186": 1.0}
        dial = self._dial(75, {"sanity": values})
        (job,) = self._plan(
            tmp_path,
            {"sanity": names},
            {"sanity": {n: 60 for n in names}},
            dial,
        )
        # --only 185 would run 185a too.
        assert job["only"] == ["184", "185", "186"]
        assert job["except"] == ["185a"]

    def test_a_left_out_bare_number_keeps_its_sibling(
        self, tmp_path: Path
    ) -> None:
        names = ["184", "185", "185a", "186"]
        values = {"184": 1.0, "185": 0.001, "185a": 1.0, "186": 1.0}
        dial = self._dial(75, {"sanity": values})
        (job,) = self._plan(
            tmp_path,
            {"sanity": names},
            {"sanity": {n: 60 for n in names}},
            dial,
        )
        assert job["only"] == ["184", "185a", "186"]
        assert job["except"] == []

    def test_rotation_is_fixed_by_the_key(self, tmp_path: Path) -> None:
        names = [str(i) for i in range(200)]
        values = {"sanity": {n: 1.0 for n in names}}
        durs = {"sanity": {n: 60 for n in names}}

        runs: list[int] = []

        def left(key: str, rotate: int = 2) -> set[str]:
            runs.append(len(runs))
            dial = self._dial(1, values, rotate=rotate, key=key)
            self._plan(tmp_path / str(len(runs)), {"sanity": names}, durs, dial)
            return set(dial.record["left_out_by"]["sanity"])

        plain = left("a", 0)
        assert len(plain) == 198
        a = left("a")
        assert a == left("a")
        assert a != left("b")
        # Rotated-in subtests come on top of the budget's.
        assert a < plain
        assert plain - a == {
            n for n in plain if sp.rotated_in("a", "sanity", n, 2)
        }

    def test_a_cost_that_fills_the_budget_exactly_fits(self) -> None:
        # 0.1 + 0.1 + 0.1 > 0.3 in floating point.
        assert sp._fill([0.1] * 4, 0.3, False) == [True, True, True, False]

    def test_bundled_values_load(self) -> None:
        for fs in ("ldiskfs", "zfs"):
            values, generated = sp.dial_values(fs)
            assert values["sanity"]["0a"] > 0
            assert generated
        with pytest.raises(sp.PlanError):
            sp.dial_values("btrfs")
