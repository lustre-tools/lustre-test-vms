"""suite_queue: a suite that needs more OSTs than its shape has gets a
copy of the shape with them (suite_shape.fit), and a subtest with a
need in SUBTEST_NEEDS runs on a shape that meets it (fit_need)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import queue_command, queue_plan
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape as ss
from tests.test_suite_plan import _script, _tree

CFG: dict[str, Any] = {"vcpus": 4, "mem": 2560, "mdt_disks": 1, "ost_disks": 2}


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


class TestFit:
    def test_other_suites_keep_their_shape(self) -> None:
        shapes = ss.shapes_from_args([], CFG)
        assert ss.fit("sanity", "single", shapes) == "single"
        assert set(shapes) == {"single", "cluster"}

    def test_sanity_ec_gets_eight_osts(self) -> None:
        shapes = ss.shapes_from_args([], CFG)
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"
        s = shapes["single-osts8"]
        assert s == {**shapes["single"], "osts": 8}
        # Its timings are its own, not the 2-OST VM's.
        assert ss.tag(s, CFG) == "single:osts=8"
        ops = sq.Ops({**CFG, "shapes": shapes}, Path("/q"))
        argv = ops.create_argv("v", "single-osts8")
        assert argv[argv.index("--ost-disks") + 1] == "8"
        # Asked again, the same shape.
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"

    def test_a_cluster_spreads_them_over_its_oss_hosts(self) -> None:
        shapes = ss.shapes_from_args(
            ["two=cluster:oss=2", "three=cluster:oss=3"], CFG
        )
        assert ss.fit("sanity-ec", "cluster", shapes) == "cluster-osts8"
        assert shapes["cluster-osts8"]["osts"] == 8
        assert ss.fit("sanity-ec", "two", shapes) == "two"
        assert ss.fit("sanity-ec", "three", shapes) == "three"
        shapes = ss.shapes_from_args(["three=cluster:oss=3,osts=2"], CFG)
        assert ss.fit("sanity-ec", "three", shapes) == "three-osts3"

    def test_a_shape_with_enough_is_used_as_it_is(self) -> None:
        shapes = ss.shapes_from_args(["big=single:osts=10"], CFG)
        assert ss.fit("sanity-ec", "big", shapes) == "big"

    def test_a_name_taken_by_another_shape(self) -> None:
        shapes = ss.shapes_from_args(["single-osts8=single:osts=8"], CFG)
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"
        shapes = ss.shapes_from_args(["single-osts8=single:mdts=2"], CFG)
        with pytest.raises(ss.ShapeError):
            ss.fit("sanity-ec", "single", shapes)


class TestQueue:
    def _run(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        *extra: str,
    ) -> dict[str, Any]:
        tree = _tree(
            tmp_path,
            {
                "sanity-ec.sh": _script(["1a", "1b", "41q"]),
                "sanity.sh": _script(["1", "2"]),
            },
        )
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

    @pytest.mark.parametrize(
        "suite,shape,gb",
        [
            ("sanity-ec", "single-osts8", 1.75),
            ("sanity-ec@cluster", "cluster-osts8", 6),
        ],
    )
    def test_dial_prices_fitted_suite(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        suite: str,
        shape: str,
        gb: float,
    ) -> None:
        values = {"sanity-ec": {"1a": 0.1, "1b": 0.2, "41q": 0.3}}
        monkeypatch.setattr(sp, "dial_values", lambda fs: (values, "fixture"))
        out = self._run(tmp_path, capsys, suite, "--dial", "50")
        rows = out["dial_table"]
        assert len(rows) == 3
        assert {(row["shape"], row["shape_gb"]) for row in rows} == {
            (shape, gb)
        }

    def test_sanity_ec_runs_on_eight_osts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._run(tmp_path, capsys, "sanity-ec", "sanity")
        by = {j["suite"]: j["shape"] for j in out["jobs"]}
        assert by == {"sanity-ec": "single-osts8", "sanity": "single"}
        assert out["config"]["shapes"]["single-osts8"]["osts"] == 8
        assert out["config"]["shapes"]["single"]["osts"] == 4

    def test_single_vm_defaults_to_two_mdts_and_four_osts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = self._run(tmp_path, capsys, "sanity")
        single = out["config"]["shapes"]["single"]
        assert (single["mdts"], single["osts"]) == (2, 4)
        assert ss.tag(single, out["config"]) == ""

    def test_on_a_named_shape_and_split(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        f = tmp_path / "subsets.json"
        f.write_text(
            json.dumps({"sanity-ec": {"single": ["1a", "1b"], "cluster": []}})
        )
        out = self._run(
            tmp_path,
            capsys,
            "sanity-ec",
            "--subtests-file",
            str(f),
            "--subtests-key",
            "split",
        )
        jobs = {j["shape"]: j["tests"] for j in out["jobs"]}
        assert jobs == {"single-osts8": ["1a", "1b"], "cluster-osts8": ["41q"]}
        assert out["config"]["shapes"]["cluster-osts8"]["osts"] == 8
        # The subtest in no list is still reported against the cluster.
        assert out["unclassified"] == {"sanity-ec": ["41q"]}

    def test_a_clash_is_refused(self, tmp_path: Path) -> None:
        shapes = ss.shapes_from_args(["single-osts8=single:mdts=2"], CFG)
        specs = [sp.SuiteSpec("sanity-ec", [], "single", "single")]
        with pytest.raises(sp.PlanError):
            queue_plan.fit_shapes(
                specs, {"shapes": shapes, "default_shape": "single"}
            )


class TestSubtestNeeds:
    def test_parse(self) -> None:
        assert ss.parse_need("mdts>=4, disk>=1G") == [
            ("mdts", ">=", "4"),
            ("disk", ">=", "1G"),
        ]
        assert ss.parse_need("remote") == [
            ("cluster", "=", "servers=combined,clients=1")
        ]
        assert ss.parse_need("cluster:mds=2") == [("cluster", "=", "mds=2")]
        for bad in (
            "mdts>4",
            "clients>=2",
            "mem>=3G",
            "remote=1",
            "cluster:mds=0",
            "cluster:color=red",
        ):
            with pytest.raises(ss.ShapeError):
                ss.parse_need(bad)

    def test_every_entry_parses(self) -> None:
        for tests in ss.SUBTEST_NEEDS.values():
            for need in tests.values():
                assert ss.parse_need(need)

    def test_raise_and_lower(self) -> None:
        shapes = ss.shapes_from_args([], {})
        assert ss.fit_need("single", ss.parse_need("mdts>=4"), shapes) == (
            "single-mdts4"
        )
        assert shapes["single-mdts4"] == {**shapes["single"], "mdts": 4}
        assert ss.fit_need("single", ss.parse_need("mdts<=1"), shapes) == (
            "single-mdts1"
        )
        assert shapes["single-mdts1"]["mdts"] == 1
        # Met already: no shape, so the subtest stays in its run.
        assert ss.fit_need("single", ss.parse_need("osts>=3"), shapes) is None
        assert ss.fit_need("single", ss.parse_need("mdts<=2"), shapes) is None

    def test_disk_sizes_compare_as_sizes(self) -> None:
        shapes = ss.shapes_from_args(["d=single:disk=2G"], {})
        # '' is create's 500M default.
        assert ss.fit_need("single", ss.parse_need("disk>=1G"), shapes) == (
            "single-disk1g"
        )
        assert shapes["single-disk1g"]["disk"] == "1G"
        assert ss.fit_need("d", ss.parse_need("disk>=1G"), shapes) is None
        assert ss.fit_need("d", ss.parse_need("disk>=5G"), shapes) == "d-disk5g"

    def test_a_shape_with_the_same_settings_is_reused(self) -> None:
        shapes = ss.shapes_from_args([], {})
        assert ss.fit("sanity-ec", "single", shapes) == "single-osts8"
        assert ss.fit_need("single", ss.parse_need("osts>=8"), shapes) == (
            "single-osts8"
        )
        shapes = ss.shapes_from_args(
            ["c2=cluster:servers=combined,clients=1"], {}
        )
        assert ss.fit_need("single", ss.parse_need("remote"), shapes) == "c2"

    def test_remote_is_a_combined_server_and_a_client(self) -> None:
        shapes = ss.shapes_from_args(["m=single:mdts=3,osts=5,disk=1G"], {})
        name = ss.fit_need("m", ss.parse_need("remote"), shapes)
        assert name == "m-remote"
        c = shapes[name]
        assert c["kind"] == ss.CLUSTER
        assert (c["servers"], c["clients"]) == ("combined", 1)
        assert (c["mdts"], c["osts"], c["disk"]) == (3, 5, "1G")
        assert ss.node_names("x", c) == ["x-srv", "x-c1"]

    def test_remote_with_a_bound(self) -> None:
        assert ss.parse_need("remote,disk>=5G") == [
            ("cluster", "=", "servers=combined,clients=1"),
            ("disk", ">=", "5G"),
        ]
        shapes = ss.shapes_from_args([], {})
        name = ss.fit_need("single", ss.parse_need("remote,disk>=5G"), shapes)
        assert name == "single-disk5g-remote"
        c = shapes[name]
        assert (c["kind"], c["mdts"], c["osts"]) == (ss.CLUSTER, 2, 4)
        assert c["disk"] == "5G"

    def test_a_cluster_spec_takes_the_rest_from_the_single_vm(self) -> None:
        shapes = ss.shapes_from_args([], {})
        name = ss.fit_need("single", ss.parse_need(ss.MDS2), shapes)
        assert name == "single-mds2-clients1"
        c = shapes[name]
        assert (c["mds"], c["mdts"], c["oss"], c["osts"]) == (2, 2, 1, 4)
        assert ss.node_names("x", c) == ["x-mds1", "x-mds2", "x-oss1", "x-c1"]
        shapes = ss.shapes_from_args([], {})
        name = ss.fit_need(
            "single", ss.parse_need("cluster:mds=2,mdts=1,clients=1"), shapes
        )
        assert shapes[name]["mdts"] == 1

    def test_a_taken_name_gets_a_number(self) -> None:
        shapes = ss.shapes_from_args(["single-mdts4=single:osts=8"], {})
        assert ss.fit_need("single", ss.parse_need("mdts>=4"), shapes) == (
            "single-mdts4-2"
        )

    def test_clusters_ignore_the_table(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(ss.SUBTEST_NEEDS, "s", {"1": "mdts>=4"})
        shapes = ss.shapes_from_args([], {})
        assert ss.subtest_shape("s", "1", "cluster", shapes) is None
        assert ss.subtest_shape("s", "2", "single", shapes) is None
        assert ss.subtest_shape("s", "1", "single", shapes) == "single-mdts4"

    def test_a_memory_floor_at_or_above_the_shape_keeps_it_apart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(ss.SUBTEST_NEEDS, "s", {"1": "mem>=3072"})
        shapes = ss.shapes_from_args(
            ["m3=single:mem=3072", "m4=single:mem=4096"], {}
        )
        assert ss.subtest_shape("s", "1", "m3", shapes) == "m3"
        assert ss.subtest_shape("s", "1", "m4", shapes) is None


class TestNeedsInTheQueue:
    def test_moved_subtests_run_together_per_shape(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setitem(
            ss.SUBTEST_NEEDS,
            "sanity",
            {
                "2": "mdts>=4",
                "3": "remote",
                "5": "mdts>=4",
                "6": "osts>=3",
                "7": "remote",
            },
        )
        tree = _tree(
            tmp_path,
            {"sanity.sh": _script(["1", "2", "3", "4", "5", "6", "7"])},
        )
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(tree),
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = json.loads(capsys.readouterr().out)
        got = [
            (j["only"], j["shape"], j["kind"], j["placed"]) for j in out["jobs"]
        ]
        # 6 needs 3 OSTs, which the single VM has: it stays in its run.
        assert got == [
            (["1", "4", "6"], "single", "single", False),
            (["2", "5"], "single-mdts4", "single", True),
            (["3", "7"], "single-remote", "cluster", True),
        ]
        argv = sq.Ops(out["config"], tmp_path).create_argv(
            "q-cl1", "single-remote"
        )
        assert argv[:3] == ["cluster", "create", "q-cl1"]
        assert "mgs+mds+oss:q-cl1-srv:2:4" in argv

    def test_memory_floors_share_one_job_per_suite(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tree = _tree(
            tmp_path,
            {
                "sanity.sh": _script(["50", "51f", "398c", "400"]),
                "sanityn.sh": _script(["16j", "16k", "16l"]),
            },
        )
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "sanityn",
                "--lustre-tree",
                str(tree),
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = json.loads(capsys.readouterr().out)
        got = sorted((j["suite"], j["only"], j["shape"]) for j in out["jobs"])
        assert got == [
            ("sanity", ["50", "400"], "single"),
            ("sanity", ["51f", "398c"], "single-mem2560"),
            ("sanityn", ["16j", "16l"], "single"),
            ("sanityn", ["16k"], "single-mem2560"),
        ]
